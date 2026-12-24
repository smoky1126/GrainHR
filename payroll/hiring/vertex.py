"""Pure-Python Google Cloud Vertex AI multimodal client (PDF, images, audio, video, YouTube).

Authenticates via:
1. Explicit Service Account JSON key (GOOGLE_APPLICATION_CREDENTIALS or company.toml [ai].credentials_file)
2. GCE VM Metadata Server (automatic on GCP VMs with an attached Service Account)
3. Local `gcloud auth application-default print-access-token` CLI fallback

Automatically falls back from primary model to fallback_model on HTTP 404/429/5xx.
"""

import base64
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from payroll.core.settings import ai_config

_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE = {"token": "", "expires_at": 0.0, "source": "", "key_path": ""}

IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
CV_ALLOWED_MIMES = IMAGE_MIMES | {"application/pdf", "video/mp4", "video/quicktime", "video/webm"}
MEDIA_ALLOWED_MIMES = {
    "audio/mp4", "audio/mpeg", "audio/wav", "audio/ogg", "audio/webm", "audio/aac", "audio/flac",
    "video/mp4", "video/quicktime", "video/webm",
}
MAX_MEDIA_BYTES = 14 * 1024 * 1024
MAX_DOC_BYTES = 18 * 1024 * 1024
MAX_IMAGE_EDGE = 1400

_EXT_TO_MIME = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}


def normalize_youtube_url(raw):
    """Normalize watch / youtu.be / shorts / embed URLs for Vertex AI fileData."""
    text = str(raw or "").strip()
    if not text:
        return ""
    match = re.search(
        r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})",
        text,
        re.I,
    )
    return f"https://www.youtube.com/watch?v={match.group(1)}" if match else ""


def normalize_mime(mime_type, filename=""):
    """Normalize iOS/browser MIME quirks (e.g. audio/x-m4a, empty MIME) using extension fallback."""
    mime = str(mime_type or "").strip().lower().split(";")[0]
    if mime in {"audio/x-m4a", "audio/m4a"}:
        return "audio/mp4"
    if mime == "audio/mp3":
        return "audio/mpeg"
    if mime == "audio/x-wav":
        return "audio/wav"
    if mime == "image/jpg":
        return "image/jpeg"
    if not mime or mime == "application/octet-stream":
        ext = Path(str(filename or "")).suffix.lower()
        return _EXT_TO_MIME.get(ext, mime)
    return mime


def compress_image_bytes(raw_bytes, mime_type="image/jpeg", max_edge=MAX_IMAGE_EDGE):
    """Downscale large phone photos / scans to <=max_edge JPEG to save tokens and latency."""
    try:
        from PIL import Image
    except ImportError:
        return raw_bytes, mime_type
    try:
        with Image.open(BytesIO(raw_bytes)) as img:
            w, h = img.size
            size_limit = 3_500_000 if max_edge > 1800 else 1_200_000
            if max(w, h) <= max_edge and len(raw_bytes) <= size_limit and mime_type in IMAGE_MIMES:
                return raw_bytes, mime_type
            if max(w, h) > max_edge:
                img.thumbnail((max_edge, max_edge))
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            buf = BytesIO()
            jpg_q = 92 if max_edge > 1800 else 84
            img.save(buf, format="JPEG", quality=jpg_q, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        return raw_bytes, mime_type


def extract_docx_text(raw_bytes):
    """Extract plain text (paragraphs + tables) from a .docx resume."""
    from docx import Document

    doc = Document(BytesIO(raw_bytes))
    lines = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells if cell.text and cell.text.strip()]
            if cells:
                lines.append(" | ".join(cells))
    return "\n".join(lines).strip()


def prepare_inline_part(
    raw_bytes,
    filename,
    mime_type="",
    allowed_mimes=CV_ALLOWED_MIMES,
    max_bytes=MAX_DOC_BYTES,
    max_image_edge=MAX_IMAGE_EDGE,
):
    """Validate and encode one uploaded file into a Vertex AI inlineData part (never touches disk)."""
    if not raw_bytes:
        raise ValueError(f"檔案 {filename} 是空的。")
    mime = normalize_mime(mime_type, filename)
    if mime in IMAGE_MIMES:
        raw_bytes, mime = compress_image_bytes(raw_bytes, mime, max_edge=max_image_edge)
    if mime not in allowed_mimes:
        raise ValueError(f"不支援的檔案格式：{filename}（{mime or '未知'}）。")
    if len(raw_bytes) > max_bytes:
        mb = max_bytes // (1024 * 1024)
        raise ValueError(f"檔案 {filename} 超過上限（{mb} MB）。")
    return {
        "inlineData": {
            "mimeType": mime,
            "data": base64.b64encode(raw_bytes).decode("ascii"),
        }
    }


def _b64url(data):
    if isinstance(data, dict):
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    elif isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = bytes(data)
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sign_sa_jwt(sa_info):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    now = int(time.time())
    header = _b64url({"alg": "RS256", "typ": "JWT"})
    claim = _b64url({
        "iss": sa_info["client_email"],
        "scope": "https://www.googleapis.com/auth/cloud-platform",
        "aud": sa_info.get("token_uri") or "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600,
    })
    unsigned = f"{header}.{claim}".encode("ascii")
    private_key = serialization.load_pem_private_key(sa_info["private_key"].encode("utf-8"), password=None)
    sig = private_key.sign(unsigned, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{claim}.{_b64url(sig)}"


def get_gcp_access_token(cfg=None):
    """Obtain a cached GCP OAuth2 Bearer token (SA JSON -> GCE Metadata -> gcloud ADC)."""
    cfg = cfg or ai_config()
    now = time.time()
    key_path = cfg.get("credentials_file") or ""
    with _TOKEN_LOCK:
        if (
            _TOKEN_CACHE["token"]
            and _TOKEN_CACHE["expires_at"] - now > 120
            and _TOKEN_CACHE.get("key_path", "") == key_path
        ):
            return _TOKEN_CACHE["token"], _TOKEN_CACHE["source"]

    # Path 1: Explicit Service Account JSON key
    if key_path and Path(key_path).is_file():
        sa = json.loads(Path(key_path).read_text(encoding="utf-8"))
        jwt_assertion = _sign_sa_jwt(sa)
        token_uri = sa.get("token_uri") or "https://oauth2.googleapis.com/token"
        body = urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt_assertion,
        }).encode("utf-8")
        req = urllib.request.Request(
            token_uri,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        token = payload["access_token"]
        ttl = int(payload.get("expires_in") or 3600)
        source = f"Service Account ({sa.get('client_email', '')})"
        with _TOKEN_LOCK:
            _TOKEN_CACHE.update(token=token, expires_at=now + ttl, source=source, key_path=key_path)
        return token, source

    # Path 2: GCE VM Metadata Server (automatic on GCP VM)
    try:
        req = urllib.request.Request(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        token = payload["access_token"]
        ttl = int(payload.get("expires_in") or 3000)
        source = "GCE VM Metadata Server"
        with _TOKEN_LOCK:
            _TOKEN_CACHE.update(token=token, expires_at=now + ttl, source=source, key_path=key_path)
        return token, source
    except Exception:
        pass

    # Path 3: Local gcloud CLI ADC fallback
    try:
        proc = subprocess.run(
            ["gcloud", "auth", "application-default", "print-access-token"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        token = (proc.stdout or "").strip()
        if proc.returncode == 0 and token:
            source = "Local gcloud ADC"
            with _TOKEN_LOCK:
                _TOKEN_CACHE.update(token=token, expires_at=now + 1800, source=source, key_path=key_path)
            return token, source
    except Exception:
        pass

    raise RuntimeError(
        "尚未偵測到 GCP 憑證：在 Google Cloud VM 上會自動使用附加的 Service Account；"
        "本機測試請先執行 `gcloud auth application-default login` 或於 company.toml `[ai]` 設定 `credentials_file`。"
    )


def vertex_endpoint(project, location, model):
    host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
    return (
        f"https://{host}/v1/projects/{urllib.parse.quote(project, safe='')}"
        f"/locations/{urllib.parse.quote(location, safe='')}"
        f"/publishers/google/models/{urllib.parse.quote(model, safe='')}:generateContent"
    )


def extract_json_from_text(text):
    """Parse strict JSON from model text, tolerating fenced markdown blocks or surrounding prose."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.I)
    if fenced:
        try:
            return json.loads(fenced.group(1).strip())
        except json.JSONDecodeError:
            pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            pass
    return None


def _post_vertex(url, token, body, timeout=120):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            detail = err.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            detail = str(err)
        return err.code, {"error": detail}


def call_vertex_ai(
    *,
    system_instruction,
    user_prompt,
    inline_parts=None,
    expect_json=True,
    temperature=0.3,
    max_output_tokens=16384,
    thinking_budget=None,
    thinking_level=None,
    cfg=None,
    transport=None,
):
    """Call Vertex AI generateContent with automatic thinking-config compatibility & fallback on HTTP 404/429/5xx."""
    cfg = cfg or ai_config()
    project = cfg.get("project") or ""
    if not project:
        raise RuntimeError(
            "尚未設定 GCP 專案編號（project）。請於 `company.toml` 的 `[ai]` 區段填入 `project`（或設定 `GRAINHR_GCP_PROJECT`）。"
        )
    location = cfg.get("location") or "global"
    active_model = cfg.get("model") or "gemini-helium"
    fallback_model = cfg.get("fallback_model") or ""

    token, _source = ("test-token", "test") if transport is not None else get_gcp_access_token(cfg)
    parts = [{"text": user_prompt}, *(list(inline_parts) if inline_parts else [])]

    eff_max_tokens = int(max_output_tokens or 16384)
    if str(thinking_level or "").upper() in {"MEDIUM", "HIGH"}:
        eff_max_tokens = max(eff_max_tokens, 32768)

    def _build_body(t_level=None, t_budget=None, max_tok=None):
        gen_cfg = {
            "temperature": float(temperature),
            "maxOutputTokens": int(max_tok or eff_max_tokens),
        }
        if expect_json:
            gen_cfg["responseMimeType"] = "application/json"
        if t_level:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": str(t_level).upper()}
        elif t_budget is not None:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": int(t_budget)}
        return {
            "systemInstruction": {"role": "system", "parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": gen_cfg,
        }

    def _extract_answer(pl):
        cands = (pl or {}).get("candidates") or []
        c0 = cands[0] if cands else {}
        cparts = (c0.get("content") or {}).get("parts") or []
        ans_parts = [p for p in cparts if not p.get("thought")]
        text = "\n".join(str(p.get("text") or "") for p in (ans_parts or cparts)).strip()
        fin = c0.get("finishReason") or "UNKNOWN"
        usage = (pl or {}).get("usageMetadata") or {}
        return text, fin, usage

    post_fn = transport or _post_vertex
    url = vertex_endpoint(project, location, active_model)

    # Prefer thinkingLevel (Gemini 3+) when requested, else thinkingBudget (Gemini 2.5+),
    # with automatic clean downgrade on HTTP 400 so every model family works seamlessly.
    if thinking_level:
        body = _build_body(t_level=thinking_level)
        status, payload = post_fn(url, token, body)
        if status == 400 and thinking_budget is not None:
            body = _build_body(t_budget=thinking_budget)
            status, payload = post_fn(url, token, body)
        if status == 400:
            body = _build_body()
            status, payload = post_fn(url, token, body)
    else:
        body = _build_body(t_budget=thinking_budget)
        status, payload = post_fn(url, token, body)
        if status == 400 and thinking_budget is not None:
            body = _build_body(t_level="LOW")
            status, payload = post_fn(url, token, body)
        if status == 400:
            body = _build_body()
            status, payload = post_fn(url, token, body)

    # If the model hit MAX_TOKENS (either burning all budget on thoughts OR truncating JSON mid-response),
    # automatically retry once with LOW thinking / capped budget and a much larger maxOutputTokens!
    if status == 200:
        raw_text, finish, usage = _extract_answer(payload)
        truncated_json = bool(expect_json and raw_text and not isinstance(extract_json_from_text(raw_text), dict))
        if finish == "MAX_TOKENS" and (not raw_text or truncated_json):
            retry_tok = min(65536, max(eff_max_tokens * 2, 49152))
            retry_body = _build_body(t_level="LOW", max_tok=retry_tok)
            r_status, r_payload = post_fn(url, token, retry_body)
            if r_status == 400:
                retry_body = _build_body(t_budget=2048, max_tok=retry_tok)
                r_status, r_payload = post_fn(url, token, retry_body)
            if r_status == 400:
                retry_body = _build_body(max_tok=retry_tok)
                r_status, r_payload = post_fn(url, token, retry_body)
            if r_status == 200:
                status, payload = r_status, r_payload

    if (
        status != 200
        and fallback_model
        and fallback_model != active_model
        and status in {403, 404, 429, 500, 502, 503, 504}
    ):
        active_model = fallback_model
        body = _build_body(t_level=thinking_level or "LOW")
        status, payload = post_fn(vertex_endpoint(project, location, active_model), token, body)
        if status == 400:
            body = _build_body()
            status, payload = post_fn(vertex_endpoint(project, location, active_model), token, body)

    if status != 200:
        detail = payload.get("error") if isinstance(payload, dict) else str(payload)
        raise RuntimeError(f"Vertex AI HTTP {status}: {str(detail)[:360]}")

    raw_text, finish, usage = _extract_answer(payload)
    if not raw_text:
        thoughts = usage.get("thoughtsTokenCount")
        extra = f"（finishReason={finish}" + (f", thoughts={thoughts}" if thoughts else "") + "）"
        raise RuntimeError(f"Vertex AI 回傳空白內容{extra}，請稍後再試。")

    parsed = extract_json_from_text(raw_text) if expect_json else None
    if expect_json and not isinstance(parsed, dict):
        thoughts = usage.get("thoughtsTokenCount")
        fin_bits = [f"finishReason={finish}"] if finish and finish != "UNKNOWN" else []
        if thoughts:
            fin_bits.append(f"thoughts={thoughts}")
        suffix = f"（{', '.join(fin_bits)}）" if fin_bits else ""
        raise RuntimeError(f"AI 回傳格式異常（無法解析 JSON）{suffix}，請重試。")

    return {
        "parsed": parsed,
        "raw_text": raw_text,
        "model": active_model,
        "usage": usage,
    }
