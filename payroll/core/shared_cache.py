"""A result remembered for every signed-in session in this process."""


def _streamlit_cache(fn, ttl):
    """Streamlit's cache is shared by every session. Skip it outside a page run."""
    try:
        from streamlit.runtime.scriptrunner_utils.script_run_context import get_script_run_ctx
    except Exception:
        try:
            from streamlit.runtime.scriptrunner import get_script_run_ctx
        except Exception:
            return None
    try:
        if get_script_run_ctx(suppress_warning=True) is None:
            return None
    except Exception:
        return None
    import streamlit as st
    return st.cache_data(ttl=ttl, show_spinner=False, max_entries=48)(fn)


def shared_cache(ttl=6 * 60 * 60):
    """Prefer Streamlit's shared cache, and fall back to a process cache."""

    def decorate(fn):
        memory = {}
        state = {"wrapped": None, "ready": False}

        def inner(*args):
            if not state["ready"]:
                try:
                    state["wrapped"] = _streamlit_cache(fn, ttl)
                except Exception:
                    state["wrapped"] = None
                state["ready"] = True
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
