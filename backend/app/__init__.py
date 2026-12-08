"""Ephemeral backend application package."""

# Single version source (W3.1): /health, the OpenAPI schema, the host CLI
# (`ephemeral --version` parses this line), the image's
# org.opencontainers.image.version label and the release tag (v<version>)
# all derive from it. tests/test_versioning.py pins the copies that cannot
# import it (Dockerfile ARG default, compose image default, install.sh).
__version__ = "0.1.0"
