// Pure selection helpers. Retain the API index so a filtered/sorted Grab picks the right source.
export function sizeValue(text) {
  const match = /^(\d+(?:\.\d+)?)\s*(B|KB|MB|GB|TB)$/i.exec((text || "").trim());
  const value = match ? Number(match[1]) * 1024 ** ["B", "KB", "MB", "GB", "TB"].indexOf(match[2].toUpperCase()) : null;
  return Number.isFinite(value) ? value : null;
}

export const releaseSource = (r) => r.indexer || r.source || "Unknown";

export function selectReleases(items, {format = "", indexer = "", sort = ""} = {}) {
  const common = ["M4B", "M4A", "MP3", "FLAC", "EPUB", "PDF", "AZW3", "MOBI"];
  const selected = items.map((item, index) => ({item, index})).filter(({item}) => {
    const fmt = (item.format || "").toUpperCase();
    const matches = !format || (format === "UNKNOWN" ? !fmt : format === "OTHER" ? fmt && !common.includes(fmt) : fmt === format);
    return matches && (!indexer || releaseSource(item) === indexer);
  });
  const key = sort.replace(/_asc$/, "");
  const ascending = sort.endsWith("_asc");
  const value = (r) => {
    const raw = key === "size" ? sizeValue(r.size) : key === "bitrate" ? Number.parseFloat(r.bitrate) : r[key];
    return typeof raw === "number" && Number.isFinite(raw) && raw >= 0 ? raw : null;
  };
  if (["size", "bitrate", "seeders", "match"].includes(key)) {
    selected.sort((a, b) => {
      const av = value(a.item), bv = value(b.item);
      return av == null && bv == null ? 0 : av == null ? 1 : bv == null ? -1 : ascending ? av - bv : bv - av;
    });
  }
  return selected;
}
