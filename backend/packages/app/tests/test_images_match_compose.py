"""T004a: pinned Testcontainers images match the local stack (`deploy/local/compose.yaml`)."""

from pathlib import Path

import yaml

from roottrail_app.testing.images import TestImages

COMPOSE = Path(__file__).resolve().parents[4] / "deploy" / "local" / "compose.yaml"
SHARED = ("PGVECTOR", "ELASTICSEARCH", "MATTERMOST")


def _split(image: str) -> tuple[str, str]:
    repository, _, tag = image.partition(":")
    return repository, tag


def _compose_images() -> dict[str, str]:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    images: dict[str, str] = {}
    for service in compose["services"].values():
        if "image" in service:
            repository, tag = _split(service["image"])
            images[repository] = tag
    return images


def test_shared_images_use_the_compose_tags() -> None:
    compose_images = _compose_images()
    for name in SHARED:
        repository, tag = _split(TestImages.all()[name])
        assert repository in compose_images, f"{name}: {repository} is not in {COMPOSE}"
        assert compose_images[repository] == tag, (
            f"{name}: TestImages pins {tag}, compose.yaml runs {compose_images[repository]}"
        )


def test_every_image_has_a_pinned_tag() -> None:
    for name, image in TestImages.all().items():
        _, tag = _split(image)
        assert tag, f"{name} has no tag"
        assert tag != "latest", f"{name} uses latest"
