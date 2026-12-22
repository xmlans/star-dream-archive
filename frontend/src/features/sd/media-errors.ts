import { msg } from "@lit/localize";

import { MediaUploadError } from "./media-upload";

import { isApiError } from "@/utils/api";

function textForCode(code: string): string {
  switch (code) {
    case "invalid_library_url":
      return msg(
        "Enter an https:// URL or relative /path/ without query or hash.",
      );
    case "invalid_title":
      return msg("Title is required (1–300 characters).");
    case "too_many_authors":
      return msg("At most 32 authors are allowed.");
    case "invalid_author":
      return msg("Each author name must be 120 characters or fewer.");
    case "invalid_description":
      return msg("Description must be 3000 characters or fewer.");
    case "org_read_only":
      return msg("This organization is read-only.");
    case "media_too_large":
      return msg("File exceeds the configured maximum upload size.");
    case "invalid_media":
    case "invalid_media_length":
    case "length_required":
    case "media_kind_mismatch":
      return msg("The uploaded file does not match the selected format.");
    case "unknown_format":
      return msg("Only PDF, EPUB, MP3 and M4B files can be uploaded.");
    case "duplicate_media":
      return msg("Another title already uses this file.");
    case "media_managed":
      return msg(
        "This title comes from Calibre-Web or Audiobookshelf. Change it there.",
      );
    case "media_not_found":
      return msg("This file no longer exists. Refresh the list.");
    case "upload_not_found":
    case "upload_closed":
    case "upload_interrupted":
      return msg("The upload was interrupted. Try again.");
    case "storage_quota_reached":
      return msg("Organization storage quota reached.");
    case "storage_full":
      return msg("No writable storage bucket has enough capacity.");
    case "integrity_error":
      return msg("Storage integrity check failed.");
    case "ingest_uncertain":
      return msg(
        "Upload outcome is uncertain; refresh the list before retrying.",
      );
    case "storage_unavailable":
      return msg("Storage backend is currently unavailable.");
    case "network":
      return msg("The connection was lost.");
    default:
      return code;
  }
}

/** What went wrong in the media library, in the visitor's language. */
export function mediaErrorText(err: unknown): string {
  if (isApiError(err)) {
    return typeof err.errorCode === "string"
      ? textForCode(err.errorCode)
      : err.message;
  }
  if (err instanceof MediaUploadError) return textForCode(err.code);
  if (err instanceof Error) return textForCode(err.message);
  return msg("Request failed.");
}
