export function LinkPreviewCard({ value }: { value: unknown }) {
  if (!value || typeof value !== 'object') return null;
  const { url, title, description, site_name, image } = value as Record<string, unknown>;
  if (typeof url !== 'string' || typeof title !== 'string' || !title.trim()) return null;
  let href: URL;
  try {
    href = new URL(url);
  } catch {
    return null;
  }
  if (!['http:', 'https:'].includes(href.protocol) || href.username || href.password) return null;
  const thumbnail = typeof image === 'string' && /^data:image\/jpeg;base64,[A-Za-z0-9+/=]{1,32768}$/.test(image) ? image : null;

  return (
    <a href={href.href} target="_blank" rel="noopener noreferrer"
      className="mt-2 block w-full max-w-xs overflow-hidden rounded-lg border border-border bg-card text-card-foreground hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring">
      {thumbnail && <img src={thumbnail} alt="" loading="lazy" className="aspect-video w-full object-cover" />}
      <span className="block space-y-1 p-3">
        <span className="line-clamp-2 text-sm font-semibold break-words">{title}</span>
        {typeof description === 'string' && description && <span className="line-clamp-2 text-xs text-muted-foreground break-words">{description}</span>}
        <span className="block truncate text-xs text-muted-foreground">{typeof site_name === 'string' && site_name || href.hostname}</span>
      </span>
    </a>
  );
}
