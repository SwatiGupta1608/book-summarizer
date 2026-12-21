import os

# Unit tests need valid settings but must never call Azure.
os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-0123")
os.environ["AI_PROVIDER"] = "fake"
