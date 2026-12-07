async (url) => {
    try {
        const resp = await fetch(url, { credentials: 'omit' });
        if (!resp.ok) return { ok: false, status: resp.status };
        const blob = await resp.blob();
        const dataUrl = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onloadend = () => resolve(String(reader.result || ''));
            reader.onerror = reject;
            reader.readAsDataURL(blob);
        });
        const idx = dataUrl.indexOf(',');
        return idx >= 0
            ? { ok: true, b64: dataUrl.slice(idx + 1) }
            : { ok: false, error: 'invalid data url' };
    } catch (err) {
        return { ok: false, error: String(err && err.message ? err.message : err) };
    }
}
