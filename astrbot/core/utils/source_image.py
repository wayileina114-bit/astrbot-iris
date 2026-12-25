"""Complete original pixel validation shared by native image consumers."""

import io

from PIL import Image, UnidentifiedImageError


class ImageInputError(ValueError):
    """Source media cannot be faithfully prepared for this request."""


class AnimatedImageInputError(ImageInputError):
    """A valid animated image needs temporal media preparation."""


class ImageIntegrityError(ImageInputError):
    """Original encoded pixels are invalid, rather than another supported mode."""


def inspect_image(body):
    """Validate full static pixel data without resizing or rewriting original bytes.

    Args:
        body: Complete original encoded image bytes.

    Returns:
        Original media type and dimensions for native inputs and drawing resources.

    Raises:
        ImageInputError: A valid animation or format needs another preparation path.
        ImageIntegrityError: Original encoded pixels fail integrity validation.
    """
    try:
        with Image.open(io.BytesIO(body)) as image:
            if getattr(image, "is_animated", False):
                raise AnimatedImageInputError(
                    "Animated image requires temporal media preparation"
                )
            media_type = {
                "PNG": "image/png",
                "JPEG": "image/jpeg",
                "WEBP": "image/webp",
                "GIF": "image/gif",
            }.get(image.format)
            if media_type is None:
                raise ImageInputError("Image format requires lossless conversion")
            dimensions = {"width": image.width, "height": image.height}
            image.verify()
        with Image.open(io.BytesIO(body)) as image:
            image.load()
    except (UnidentifiedImageError, OSError, SyntaxError) as error:
        raise ImageIntegrityError("Image source failed integrity validation") from error
    return media_type, dimensions
