from app.checks.typosquat import find_similar, normalize_package_name


def test_find_similar_reqeusts():
    similar = find_similar("reqeusts")
    assert "requests" in similar


def test_find_similar_numpyy():
    similar = find_similar("numpyy")
    assert "numpy" in similar


def test_find_similar_identical_requests():
    # Identical package name should not be returned as similar
    similar = find_similar("requests")
    assert "requests" not in similar
    assert similar == []


def test_find_similar_top_package_not_flagged_against_sibling():
    # httpx is itself in top_packages.txt and must not be flagged as similar to httpx2
    assert find_similar("httpx") == []


def test_find_similar_pep503_normalized_match():
    # email_validator and email-validator are identical under PEP 503 normalization
    assert normalize_package_name("Email_Validator.Test") == "email-validator-test"
    assert find_similar("email_validator") == []
