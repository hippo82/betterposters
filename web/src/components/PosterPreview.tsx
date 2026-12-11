import { useEffect, useState } from "react";

/** The btttr.cc option set a preview asks for, in the form's own vocabulary. */
export interface PreviewOptions {
  lang: string;
  ratingSource: string;
  trendTags: boolean;
  qualityTags: boolean;
  showGenre: boolean;
  showRating: boolean;
  ageRating: boolean;
}

const DEFAULT_SAMPLE = "tt0111161";
const DEBOUNCE_MS = 300;

const CONTROL =
  "min-h-11 rounded-panel border border-line bg-surface px-2 text-[12px] text-ink md:min-h-8";

/** The preview URL for one sample id and option set.
 *
 * The query keys and order are the server's contract (`app/gui.py`): a flag is
 * `1`/`0`, absent keys would fall back to the *stored* settings, and this
 * component exists precisely to show the unsaved form, so every key is sent.
 */
export function posterPreviewUrl(
  imdbId: string,
  options: PreviewOptions,
): string {
  const params = new URLSearchParams();
  params.set("trend", options.trendTags ? "1" : "0");
  params.set("quality", options.qualityTags ? "1" : "0");
  params.set("genre", options.showGenre ? "1" : "0");
  params.set("rating", options.showRating ? "1" : "0");
  params.set("age", options.ageRating ? "1" : "0");
  params.set("rs", options.ratingSource);
  params.set("lang", options.lang);
  return `/api/preview/poster/${
    encodeURIComponent(imdbId)
  }?${params.toString()}`;
}

/**
 * The generated poster for a sample id, rendered from the form's current
 * options. Every option change schedules a new image; the 300 ms debounce keeps
 * a toggle or a select from re-fetching on each intermediate render.
 */
export function PosterPreview({ options }: { options: PreviewOptions }) {
  const [sample, setSample] = useState(DEFAULT_SAMPLE);
  const imdbId = sample.trim();
  const target = imdbId ? posterPreviewUrl(imdbId, options) : null;
  const [src, setSrc] = useState(target);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (target === null) return;
    const id = window.setTimeout(() => {
      setSrc(target);
    }, DEBOUNCE_MS);
    return () => window.clearTimeout(id);
  }, [target]);

  // A failed image belongs to the option set that produced it: as soon as the
  // sample id or an option moves, the placeholder gives way and the box waits
  // for the debounced fetch instead of flashing "unavailable" for 300 ms.
  useEffect(() => {
    setFailed(false);
  }, [target]);

  return (
    <figure className="m-0 w-[224px] max-w-full rounded-panel border border-line bg-surface p-3 lg:w-full">
      <figcaption className="mb-2 text-[11px] text-muted">
        Poster preview
      </figcaption>
      <div className="relative mx-auto aspect-[2/3] w-[200px] overflow-hidden rounded-panel border border-line-subtle bg-surface">
        {target !== null && !failed
          ? (
            <img
              src={src ?? target}
              alt={`Poster preview for ${imdbId}`}
              width={200}
              height={300}
              onError={() => setFailed(true)}
              className="h-full w-full object-cover"
            />
          )
          : (
            <p className="flex h-full items-center justify-center p-2 text-center text-[11px] text-muted">
              {imdbId ? "Preview unavailable" : "Enter an IMDb id"}
            </p>
          )}
      </div>
      <label
        htmlFor="poster-preview-sample"
        className="mt-3 flex flex-col gap-1 text-[11px] text-muted"
      >
        Sample IMDb id
        <input
          id="poster-preview-sample"
          type="text"
          value={sample}
          onChange={(event) => setSample(event.target.value)}
          spellCheck={false}
          autoComplete="off"
          className={`${CONTROL} w-full font-mono`}
        />
      </label>
    </figure>
  );
}
