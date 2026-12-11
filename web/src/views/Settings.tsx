import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  type FormEvent,
  type ReactNode,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  ApiError,
  getSettings,
  patchSettings,
  type Settings as SettingsSnapshot,
  type SettingsPatch,
  testJellyfin,
} from "../api";
import {
  PosterPreview,
  type PreviewOptions,
} from "../components/PosterPreview";

const CONTROL =
  "min-h-11 rounded-panel border border-line bg-surface px-2.5 text-[12px] text-ink md:min-h-8";
const BUTTON =
  "inline-flex min-h-11 items-center justify-center rounded-panel border px-2.5 text-[12px] transition-colors duration-150 ease-out active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50 md:min-h-8";
const PRIMARY =
  `${BUTTON} border-accent-strong bg-accent-strong font-medium text-white hover:bg-accent-strong-hover`;
const SECONDARY =
  `${BUTTON} border-line bg-surface text-ink hover:border-accent`;

/** Closed sets mirrored from `app/settings.py`; the server rejects anything else. */
const LANGUAGES: ReadonlyArray<{ value: string; label: string }> = [
  { value: "en", label: "English" },
  { value: "es", label: "Spanish" },
  { value: "fr", label: "French" },
  { value: "de", label: "German" },
  { value: "it", label: "Italian" },
  { value: "nl", label: "Dutch" },
  { value: "pl", label: "Polish" },
  { value: "ru", label: "Russian" },
  { value: "tr", label: "Turkish" },
  { value: "ar", label: "Arabic" },
  { value: "ja", label: "Japanese" },
  { value: "ko", label: "Korean" },
  { value: "zh", label: "Chinese" },
  { value: "hi", label: "Hindi" },
  { value: "sv", label: "Swedish" },
  { value: "cs", label: "Czech" },
];

const RATING_SOURCES: ReadonlyArray<{ value: string; label: string }> = [
  { value: "avg", label: "Average" },
  { value: "IM", label: "IMDb" },
  { value: "TM", label: "TMDB" },
  { value: "RT", label: "Rotten Tomatoes" },
  { value: "MC", label: "Metacritic" },
  { value: "TR", label: "Trakt" },
  { value: "LB", label: "Letterboxd" },
  { value: "RE", label: "Roger Ebert" },
];

/** Numeric inputs are edited as text so a half-typed value is not coerced. */
const NUMBER_FIELDS = [
  "check_workers",
  "run_interval_minutes",
  "api_rate_limit",
  "api_global_refresh_limit",
  "api_status_rate_limit",
  "auth_fail_limit",
  "auth_lockout_minutes",
] as const;

interface FormState {
  jellyfin_url: string;
  jellyfin_api_key: string;
  poster_lang: string;
  poster_rating_source: string;
  poster_trend_tags: boolean;
  poster_quality_tags: boolean;
  poster_show_genre: boolean;
  poster_show_rating: boolean;
  poster_age_rating: boolean;
  update_seasons: boolean;
  check_workers: string;
  run_interval_minutes: string;
  api_rate_limit: string;
  api_global_refresh_limit: string;
  api_status_rate_limit: string;
  auth_fail_limit: string;
  auth_lockout_minutes: string;
}

type Notice = { tone: "success" | "error"; text: string };

function toForm(settings: SettingsSnapshot): FormState {
  return {
    jellyfin_url: settings.jellyfin_url,
    jellyfin_api_key: "",
    poster_lang: settings.poster_lang,
    poster_rating_source: settings.poster_rating_source,
    poster_trend_tags: settings.poster_trend_tags,
    poster_quality_tags: settings.poster_quality_tags,
    poster_show_genre: settings.poster_show_genre,
    poster_show_rating: settings.poster_show_rating,
    poster_age_rating: settings.poster_age_rating,
    update_seasons: settings.update_seasons,
    check_workers: String(settings.check_workers),
    run_interval_minutes: String(settings.run_interval_minutes),
    api_rate_limit: String(settings.api_rate_limit),
    api_global_refresh_limit: String(settings.api_global_refresh_limit),
    api_status_rate_limit: String(settings.api_status_rate_limit),
    auth_fail_limit: String(settings.auth_fail_limit),
    auth_lockout_minutes: String(settings.auth_lockout_minutes),
  };
}

/**
 * The patch a form holds over its saved snapshot.
 *
 * Only fields that differ are included, so one edit cannot overwrite a value
 * another tab saved in the meantime. A blank key is never part of the patch:
 * the field is write-only and clearing it must not wipe the stored key.
 */
function diff(form: FormState, saved: SettingsSnapshot): SettingsPatch {
  const patch: SettingsPatch = {};
  const url = form.jellyfin_url.trim();
  if (url !== saved.jellyfin_url) patch.jellyfin_url = url;
  if (form.poster_lang !== saved.poster_lang) {
    patch.poster_lang = form.poster_lang;
  }
  if (form.poster_rating_source !== saved.poster_rating_source) {
    patch.poster_rating_source = form.poster_rating_source;
  }
  if (form.poster_trend_tags !== saved.poster_trend_tags) {
    patch.poster_trend_tags = form.poster_trend_tags;
  }
  if (form.poster_quality_tags !== saved.poster_quality_tags) {
    patch.poster_quality_tags = form.poster_quality_tags;
  }
  if (form.poster_show_genre !== saved.poster_show_genre) {
    patch.poster_show_genre = form.poster_show_genre;
  }
  if (form.poster_show_rating !== saved.poster_show_rating) {
    patch.poster_show_rating = form.poster_show_rating;
  }
  if (form.poster_age_rating !== saved.poster_age_rating) {
    patch.poster_age_rating = form.poster_age_rating;
  }
  if (form.update_seasons !== saved.update_seasons) {
    patch.update_seasons = form.update_seasons;
  }
  for (const field of NUMBER_FIELDS) {
    const raw = form[field].trim();
    if (raw !== String(saved[field])) patch[field] = Number(raw);
  }
  const key = form.jellyfin_api_key.trim();
  if (key) patch.jellyfin_api_key = key;
  return patch;
}

/** The form after a save: the stored snapshot, except for every field the
 * draft still differs on, which keeps exactly what the user typed.
 *
 * `leftover` is the draft's own difference against the response, so a field
 * that was part of the request and still holds the sent value takes the stored
 * (normalised) one, while anything typed while the request was open survives.
 */
function rebaseForm(
  updated: SettingsSnapshot,
  draft: FormState,
  leftover: SettingsPatch,
): FormState {
  const next = toForm(updated);
  if (leftover.jellyfin_url !== undefined) {
    next.jellyfin_url = draft.jellyfin_url;
  }
  if (leftover.poster_lang !== undefined) next.poster_lang = draft.poster_lang;
  if (leftover.poster_rating_source !== undefined) {
    next.poster_rating_source = draft.poster_rating_source;
  }
  if (leftover.poster_trend_tags !== undefined) {
    next.poster_trend_tags = draft.poster_trend_tags;
  }
  if (leftover.poster_quality_tags !== undefined) {
    next.poster_quality_tags = draft.poster_quality_tags;
  }
  if (leftover.poster_show_genre !== undefined) {
    next.poster_show_genre = draft.poster_show_genre;
  }
  if (leftover.poster_show_rating !== undefined) {
    next.poster_show_rating = draft.poster_show_rating;
  }
  if (leftover.poster_age_rating !== undefined) {
    next.poster_age_rating = draft.poster_age_rating;
  }
  if (leftover.update_seasons !== undefined) {
    next.update_seasons = draft.update_seasons;
  }
  for (const field of NUMBER_FIELDS) {
    if (leftover[field] !== undefined) next[field] = draft[field];
  }
  if (leftover.jellyfin_api_key !== undefined) {
    next.jellyfin_api_key = draft.jellyfin_api_key;
  }
  return next;
}

function previewOptions(form: FormState): PreviewOptions {
  return {
    lang: form.poster_lang,
    ratingSource: form.poster_rating_source,
    trendTags: form.poster_trend_tags,
    qualityTags: form.poster_quality_tags,
    showGenre: form.poster_show_genre,
    showRating: form.poster_show_rating,
    ageRating: form.poster_age_rating,
  };
}

function describeError(error: Error): string {
  if (error.name === "TimeoutError" || error.name === "AbortError") {
    return "The console got no answer from the server. Try again.";
  }
  if (error instanceof ApiError) return error.message;
  return error.message || "The request failed.";
}

function describedBy(
  id: string,
  hint: string | undefined,
  error: string | undefined,
): string | undefined {
  const ids = [hint ? `${id}-hint` : null, error ? `${id}-error` : null].filter(
    Boolean,
  );
  return ids.length > 0 ? ids.join(" ") : undefined;
}

interface TextFieldProps {
  id: string;
  label: string;
  value: string;
  onValueChange: (value: string) => void;
  error?: string;
  hint?: string;
  type?: "text" | "url" | "password" | "number";
  placeholder?: string;
  disabled?: boolean;
  min?: number;
  max?: number;
  mono?: boolean;
  autoComplete?: string;
  /** Width utilities for the control itself, so it never fills its row. */
  controlClassName?: string;
}

function TextField({
  id,
  label,
  value,
  onValueChange,
  error,
  hint,
  type = "text",
  placeholder,
  disabled,
  min,
  max,
  mono,
  autoComplete,
  controlClassName,
}: TextFieldProps) {
  return (
    <div className="flex flex-col gap-1">
      <label htmlFor={id} className="text-[11px] text-muted">
        {label}
      </label>
      <input
        id={id}
        type={type}
        value={value}
        min={min}
        max={max}
        placeholder={placeholder}
        disabled={disabled}
        autoComplete={autoComplete}
        onChange={(event) => onValueChange(event.target.value)}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy(id, hint, error)}
        className={`${CONTROL} ${mono ? "font-mono" : ""} ${
          controlClassName ?? ""
        } disabled:opacity-60`}
      />
      {hint
        ? <p id={`${id}-hint`} className="text-[11px] text-muted">{hint}</p>
        : null}
      {error
        ? <p id={`${id}-error`} className="text-[11px] text-danger">{error}</p>
        : null}
    </div>
  );
}

interface SelectFieldProps {
  id: string;
  label: string;
  value: string;
  options: ReadonlyArray<{ value: string; label: string }>;
  onValueChange: (value: string) => void;
  error?: string;
  /** Width utilities for the select itself, so it never fills its row. */
  controlClassName?: string;
}

function SelectField({
  id,
  label,
  value,
  options,
  onValueChange,
  error,
  controlClassName,
}: SelectFieldProps) {
  return (
    <div className="flex flex-col gap-1">
      <label htmlFor={id} className="text-[11px] text-muted">
        {label}
      </label>
      <select
        id={id}
        value={value}
        onChange={(event) => onValueChange(event.target.value)}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy(id, undefined, error)}
        className={`${CONTROL} ${controlClassName ?? ""}`}
      >
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
      {error
        ? <p id={`${id}-error`} className="text-[11px] text-danger">{error}</p>
        : null}
    </div>
  );
}

interface ToggleProps {
  id: string;
  label: string;
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  error?: string;
}

function Toggle({ id, label, checked, onCheckedChange, error }: ToggleProps) {
  return (
    <div className="flex flex-col gap-1">
      <label
        htmlFor={id}
        className="flex min-h-11 items-center gap-2 text-[12px] md:min-h-8"
      >
        <input
          id={id}
          type="checkbox"
          checked={checked}
          onChange={(event) => onCheckedChange(event.target.checked)}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? `${id}-error` : undefined}
          className="size-4 shrink-0 accent-accent"
        />
        {label}
      </label>
      {error
        ? (
          <p id={`${id}-error`} className="pl-6 text-[11px] text-danger">
            {error}
          </p>
        )
        : null}
    </div>
  );
}

function Section({
  id,
  title,
  description,
  children,
}: {
  id: string;
  title: string;
  description?: string;
  children: ReactNode;
}) {
  return (
    <section
      aria-labelledby={`${id}-heading`}
      className="mt-6 max-w-[840px]"
    >
      <h2 id={`${id}-heading`} className="text-[13px] font-semibold">
        {title}
      </h2>
      {description
        ? <p className="mt-1 text-[12px] text-muted">{description}</p>
        : null}
      <div className="mt-3">{children}</div>
    </section>
  );
}

export function Settings() {
  const queryClient = useQueryClient();
  const saved = useQuery({
    queryKey: ["settings"],
    queryFn: ({ signal }) => getSettings(signal),
    staleTime: Infinity,
  });
  const [form, setForm] = useState<FormState | null>(null);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [notice, setNotice] = useState<Notice | null>(null);
  const [replacingKey, setReplacingKey] = useState(false);
  const [probe, setProbe] = useState<Notice | null>(null);
  const formRef = useRef<HTMLFormElement | null>(null);
  const [validationAttempt, setValidationAttempt] = useState(0);
  /** The revision this form already reflects; a save of our own must not
   * replace drafts that were typed while its request was in flight. */
  const appliedRevision = useRef<number | null>(null);

  const base = saved.data;

  // The saved snapshot is the baseline: it fills the form on load and again
  // when a snapshot this form has not seen arrives. A revision this form
  // already reflects is skipped, so a save's own response cannot wipe a draft.
  useEffect(() => {
    if (!base) return;
    if (appliedRevision.current === base.revision) return;
    appliedRevision.current = base.revision;
    setForm(toForm(base));
  }, [base]);

  // A rejected save is announced by the summary; the field that carries the
  // first error takes the focus so a long form is not a hunt. Runs after the
  // commit, which is why it reads the DOM instead of a ref map.
  useEffect(() => {
    if (validationAttempt === 0) return;
    formRef.current?.querySelector<HTMLElement>('[aria-invalid="true"]')
      ?.focus();
  }, [validationAttempt]);

  const patch = form && base ? diff(form, base) : {};
  const dirty = Object.keys(patch).length > 0;
  const keyConfigured = base?.jellyfin_api_key_set === true;
  const replacing = replacingKey || !keyConfigured;

  const save = useMutation<SettingsSnapshot, Error, SettingsPatch>({
    mutationFn: (body) => patchSettings(body),
    onSuccess: (updated, sent) => {
      appliedRevision.current = updated.revision;
      queryClient.setQueryData(["settings"], updated);
      // A key that was sent and is still exactly the draft has done its job:
      // keeping it would leave plaintext in the DOM and the form permanently
      // dirty, so it is blanked before the leftovers are computed. A different
      // key typed while the PATCH was open is a real unsaved edit and survives.
      const keySent = sent.jellyfin_api_key;
      const keyHandled = form !== null && keySent !== undefined &&
        form.jellyfin_api_key.trim() === keySent;
      const draft = form && keyHandled
        ? { ...form, jellyfin_api_key: "" }
        : form;
      // Only the fields that still hold what was sent take the stored value;
      // anything typed while the PATCH was in flight keeps its draft and stays
      // dirty, so "Saved" is never a claim about edits it did not send.
      const leftover = draft ? diff(draft, updated) : {};
      setForm(draft ? rebaseForm(updated, draft, leftover) : toForm(updated));
      setErrors({});
      if (leftover.jellyfin_api_key === undefined) setReplacingKey(false);
      setNotice({
        tone: "success",
        text: Object.keys(leftover).length > 0
          ? "Saved — later edits are still unsaved."
          : "Saved",
      });
    },
    onError: (error) => {
      if (error instanceof ApiError && error.status === 422) {
        const fields = error.errors;
        setErrors(fields);
        setNotice({
          tone: "error",
          text: Object.keys(fields).length > 0
            ? "Not saved — fix the highlighted fields."
            : error.message,
        });
        // The summary is announced; the field itself gets the focus so a long
        // form does not leave the user hunting for the input to fix.
        setValidationAttempt((current) => current + 1);
        return;
      }
      setNotice({ tone: "error", text: `Not saved — ${describeError(error)}` });
    },
  });

  const probeRun = useMutation({
    mutationFn: () => {
      const url = form?.jellyfin_url.trim() ?? "";
      const key = form?.jellyfin_api_key.trim() ?? "";
      return testJellyfin({ url, ...(key ? { api_key: key } : {}) });
    },
    onSuccess: (result) => {
      setProbe(
        result.ok
          ? {
            tone: "success",
            text: `Connected to ${result.name} ${result.version}`,
          }
          : { tone: "error", text: result.error },
      );
    },
    onError: (error) => setProbe({ tone: "error", text: describeError(error) }),
  });

  function edit<K extends keyof FormState>(field: K, value: FormState[K]) {
    setForm((current) => (current ? { ...current, [field]: value } : current));
    setNotice(null);
    setErrors((current) => {
      if (!(field in current)) return current;
      const next = { ...current };
      delete next[field];
      return next;
    });
  }

  function reset() {
    if (!base) return;
    setForm(toForm(base));
    setErrors({});
    setNotice(null);
    setReplacingKey(false);
  }

  function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!dirty) return;
    save.mutate(patch);
  }

  if (saved.isError) {
    return (
      <div
        role="alert"
        className="mt-4 rounded-panel border border-danger/40 bg-surface p-3 text-[12px] text-danger"
      >
        <p>Could not load the settings. {saved.error.message}</p>
        <button
          type="button"
          onClick={() => void saved.refetch()}
          className={`${SECONDARY} mt-2`}
        >
          Retry
        </button>
      </div>
    );
  }

  if (!form || !base) {
    return (
      <p role="status" className="mt-4 text-[13px] text-muted">
        Loading settings…
      </p>
    );
  }

  return (
    <form noValidate onSubmit={onSubmit} ref={formRef} className="mt-4">
      <p className="text-[12px] text-muted">
        Everything here is stored in the console and applies to the next run —
        no restart needed.
      </p>

      <Section
        id="settings-jellyfin"
        title="Jellyfin"
        description="Where the library is read from and posters are uploaded to."
      >
        <div className="grid max-w-[560px] gap-3 sm:grid-cols-2 sm:gap-x-6">
          <TextField
            id="settings-jellyfin-url"
            label="Server URL"
            type="url"
            mono
            value={form.jellyfin_url}
            onValueChange={(value) => edit("jellyfin_url", value)}
            placeholder="http://jellyfin:8096"
            hint="http(s), no trailing slash."
            error={errors.jellyfin_url}
          />
          <div className="flex flex-col gap-2">
            <TextField
              id="settings-jellyfin-key"
              label="API key"
              type="password"
              mono
              value={form.jellyfin_api_key}
              onValueChange={(value) => edit("jellyfin_api_key", value)}
              autoComplete="new-password"
              placeholder={keyConfigured
                ? "configured — blank keeps the stored key"
                : "not set"}
              disabled={!replacing}
              hint={keyConfigured
                ? replacing
                  ? "A blank field keeps the stored key."
                  : "A key is stored; replace it only when it changed."
                : undefined}
              error={errors.jellyfin_api_key}
            />
            {keyConfigured
              ? (
                <div>
                  <button
                    type="button"
                    onClick={() => {
                      setReplacingKey((current) => !current);
                      setForm((current) =>
                        current ? { ...current, jellyfin_api_key: "" } : current
                      );
                    }}
                    className={SECONDARY}
                  >
                    {replacingKey ? "Keep stored key" : "Replace key"}
                  </button>
                </div>
              )
              : null}
          </div>
        </div>
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button
            type="button"
            onClick={() => {
              setProbe(null);
              probeRun.mutate();
            }}
            disabled={probeRun.isPending}
            className={SECONDARY}
          >
            {probeRun.isPending ? "Testing…" : "Test connection"}
          </button>
          <p
            aria-live="polite"
            className={`min-h-5 text-[12px] ${
              probe?.tone === "error" ? "text-danger" : "text-ok"
            }`}
          >
            {probe?.text}
          </p>
        </div>
      </Section>

      <Section
        id="settings-poster"
        title="Poster"
        description="What the generated poster shows. The preview follows the form, not the saved settings."
      >
        <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_232px] lg:gap-8">
          <div className="grid content-start gap-3 sm:grid-cols-2">
            <SelectField
              id="settings-poster-lang"
              label="Language"
              value={form.poster_lang}
              options={LANGUAGES}
              onValueChange={(value) => edit("poster_lang", value)}
              error={errors.poster_lang}
              controlClassName="w-56"
            />
            <SelectField
              id="settings-poster-rating-source"
              label="Rating source"
              value={form.poster_rating_source}
              options={RATING_SOURCES}
              onValueChange={(value) => edit("poster_rating_source", value)}
              error={errors.poster_rating_source}
              controlClassName="w-56"
            />
            <Toggle
              id="settings-poster-trend"
              label="Trending tags"
              checked={form.poster_trend_tags}
              onCheckedChange={(value) => edit("poster_trend_tags", value)}
              error={errors.poster_trend_tags}
            />
            <Toggle
              id="settings-poster-quality"
              label="Quality tags"
              checked={form.poster_quality_tags}
              onCheckedChange={(value) => edit("poster_quality_tags", value)}
              error={errors.poster_quality_tags}
            />
            <Toggle
              id="settings-poster-genre"
              label="Show genre"
              checked={form.poster_show_genre}
              onCheckedChange={(value) => edit("poster_show_genre", value)}
              error={errors.poster_show_genre}
            />
            <Toggle
              id="settings-poster-rating"
              label="Show rating"
              checked={form.poster_show_rating}
              onCheckedChange={(value) => edit("poster_show_rating", value)}
              error={errors.poster_show_rating}
            />
            <Toggle
              id="settings-poster-age"
              label="Age rating"
              checked={form.poster_age_rating}
              onCheckedChange={(value) => edit("poster_age_rating", value)}
              error={errors.poster_age_rating}
            />
          </div>
          <div className="flex justify-center lg:block lg:self-start">
            <PosterPreview options={previewOptions(form)} />
          </div>
        </div>
      </Section>

      <Section
        id="settings-run"
        title="Run"
        description="How often the library is checked and how much of it at once. A changed interval applies from the next cycle; restarting the app runs one cycle right away."
      >
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <TextField
            id="settings-run-interval"
            label="Interval (minutes)"
            type="number"
            controlClassName="w-32"
            min={1}
            value={form.run_interval_minutes}
            onValueChange={(value) => edit("run_interval_minutes", value)}
            error={errors.run_interval_minutes}
          />
          <TextField
            id="settings-run-workers"
            label="Check workers"
            type="number"
            controlClassName="w-32"
            min={1}
            max={50}
            value={form.check_workers}
            onValueChange={(value) => edit("check_workers", value)}
            error={errors.check_workers}
          />
          <div className="flex flex-col justify-end">
            <Toggle
              id="settings-run-seasons"
              label="Update season posters"
              checked={form.update_seasons}
              onCheckedChange={(value) => edit("update_seasons", value)}
              error={errors.update_seasons}
            />
          </div>
        </div>
      </Section>

      <Section
        id="settings-limits"
        title="Limits"
        description="Throttles for the public API. Values are per minute unless stated."
      >
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <TextField
            id="settings-limit-refresh"
            label="Refresh requests per client"
            type="number"
            controlClassName="w-32"
            min={1}
            value={form.api_rate_limit}
            onValueChange={(value) => edit("api_rate_limit", value)}
            error={errors.api_rate_limit}
          />
          <TextField
            id="settings-limit-refresh-global"
            label="Refresh requests, all clients"
            type="number"
            controlClassName="w-32"
            min={1}
            value={form.api_global_refresh_limit}
            onValueChange={(value) => edit("api_global_refresh_limit", value)}
            error={errors.api_global_refresh_limit}
          />
          <TextField
            id="settings-limit-status"
            label="Status requests per client"
            type="number"
            controlClassName="w-32"
            min={1}
            value={form.api_status_rate_limit}
            onValueChange={(value) => edit("api_status_rate_limit", value)}
            error={errors.api_status_rate_limit}
          />
          <TextField
            id="settings-limit-auth-fails"
            label="Failed logins before lockout"
            type="number"
            controlClassName="w-32"
            min={1}
            value={form.auth_fail_limit}
            onValueChange={(value) => edit("auth_fail_limit", value)}
            error={errors.auth_fail_limit}
          />
          <TextField
            id="settings-limit-lockout"
            label="Lockout (minutes)"
            type="number"
            controlClassName="w-32"
            min={1}
            value={form.auth_lockout_minutes}
            onValueChange={(value) => edit("auth_lockout_minutes", value)}
            error={errors.auth_lockout_minutes}
          />
        </div>
      </Section>

      <div className="sticky bottom-0 z-10 -mx-4 mt-6 flex flex-wrap items-center gap-3 border-t border-line-subtle bg-canvas px-4 py-3 md:-mx-6 md:px-6">
        <button
          type="submit"
          disabled={!dirty || save.isPending}
          className={PRIMARY}
        >
          {save.isPending ? "Saving…" : "Save"}
        </button>
        <button
          type="button"
          onClick={reset}
          disabled={!dirty || save.isPending}
          className={SECONDARY}
        >
          Reset
        </button>
        <p
          aria-live="polite"
          className="min-h-5 text-[12px] text-muted"
        >
          {notice
            ? (
              <span
                className={notice.tone === "success"
                  ? "text-ok"
                  : "text-danger"}
              >
                {notice.text}
              </span>
            )
            : dirty
            ? "Unsaved changes"
            : null}
        </p>
      </div>
    </form>
  );
}
