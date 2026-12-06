"""A result remembered across calls, optionally backed by a web-layer cache."""

_cache_backend = None


def set_cache_backend(factory):
    """Register a shared cache wrapper factory (e.g. Streamlit cache_data)."""
    global _cache_backend
    _cache_backend = factory


def shared_cache(ttl=6 * 60 * 60):
    """Prefer the registered shared cache backend, and fall back to a process dict."""

    def decorate(fn):
        memory = {}
        state = {"wrapped": None, "backend": None}

        def inner(*args):
            backend = _cache_backend
            if backend is not state["backend"]:
                state["backend"] = backend
                if backend is not None:
                    try:
                        state["wrapped"] = backend(fn, ttl)
                    except Exception:
                        state["wrapped"] = None
                else:
                    state["wrapped"] = None
            wrapped = state["wrapped"]
            if wrapped is not None:
                try:
                    return wrapped(*args)
                except Exception:
                    pass
            if args not in memory:
                memory[args] = fn(*args)
            return memory[args]

        def clear():
            memory.clear()
            wrapped = state["wrapped"]
            if wrapped is not None:
                try:
                    wrapped.clear()
                except Exception:
                    pass

        inner.clear = clear
        return inner

    return decorate
