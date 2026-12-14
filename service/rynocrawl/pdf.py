"""Reading a PDF's text. This module imports pypdf and nothing of the service,
so the worker process can load it alone.
"""

import io

import pypdf


def read(data):
    """A PDF's text, page by page, and its metadata: {"text", "meta"}.

    A PDF that cannot be read is {"problem": "password"}, or {"problem":
    "unreadable", "error": the exception's class name}. The name is all that is
    kept of an error: its message can quote the file, which is the site's text.
    """
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            return {"problem": "password"}
        texts = []
        for page in reader.pages:
            try:
                text = (page.extract_text() or "").strip()
            except Exception:  # one bad page should not lose the rest
                text = ""
            if text:
                texts.append(text)
        meta: dict[str, int | str] = {"numPages": len(reader.pages)}
        info = reader.metadata
        for attr, name in (("title", "title"), ("author", "author"), ("subject", "description")):
            v = getattr(info, attr, None) if info is not None else None
            if isinstance(v, str) and v.strip():
                meta[name] = " ".join(v.split())
    except Exception as exc:  # pypdf's errors are many and all mean unreadable
        return {"problem": "unreadable", "error": type(exc).__name__}
    return {"text": "\n\n".join(texts), "meta": meta}
