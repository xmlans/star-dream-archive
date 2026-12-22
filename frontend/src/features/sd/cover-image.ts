/** Prepare a picture from the user's device to be a collection cover. */

/** Largest side of the stored picture, enough for the widest card. */
const MAX_SIDE = 1600;
/** The server refuses anything above 2 MB. */
const MAX_BYTES = 2_000_000;

export const COVER_TYPES = [
  "image/jpeg",
  "image/png",
  "image/webp",
  "image/gif",
  "image/avif",
];

/** The picture can't be read or is not one of the supported types. */
export class CoverImageError extends Error {}

export function fitCover(
  width: number,
  height: number,
  max = MAX_SIDE,
): [number, number] {
  const scale = Math.min(1, max / Math.max(width, height));
  return [
    Math.max(1, Math.round(width * scale)),
    Math.max(1, Math.round(height * scale)),
  ];
}

/**
 * Turn any supported picture into a JPEG below the size limit. Photos from a
 * phone are far larger than that, and redrawing also drops their location.
 */
export async function prepareCover(file: File): Promise<File> {
  if (!COVER_TYPES.includes(file.type)) {
    throw new CoverImageError(`type: ${file.type}`);
  }

  let image: ImageBitmap;
  try {
    image = await createImageBitmap(file);
  } catch (err) {
    throw new CoverImageError(`unreadable: ${String(err)}`);
  }

  try {
    const canvas = document.createElement("canvas");
    [canvas.width, canvas.height] = fitCover(image.width, image.height);
    const context = canvas.getContext("2d");
    if (!context) throw new CoverImageError("no canvas");

    // JPEG has no transparency
    context.fillStyle = "#fff";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.imageSmoothingQuality = "high";
    context.drawImage(image, 0, 0, canvas.width, canvas.height);

    for (const quality of [0.88, 0.75, 0.5]) {
      const blob = await new Promise<Blob | null>((resolve) =>
        canvas.toBlob(resolve, "image/jpeg", quality),
      );
      if (blob && blob.size <= MAX_BYTES) {
        const name = file.name.replace(/\.[^.]*$/, "") || "cover";
        return new File([blob], `${name}.jpg`, { type: blob.type });
      }
    }
  } finally {
    image.close();
  }
  throw new CoverImageError("too large");
}
