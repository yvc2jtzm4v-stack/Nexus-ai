"""Regression: v0.9 risk display must match active settings 0.25% / 1x."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.pop("DATABASE_URL", None)
import main

def test_risk_constants():
    assert main.MAX_RISK_PERCENT == 0.25
    assert main.MAX_LEVERAGE == 1
    assert main.AUTOPILOT_RISK_PERCENT == 0.25
    assert main.AUTOPILOT_LEVERAGE == 1

def test_request_validation_bounds():
    import pytest
    from pydantic import ValidationError
    main.PaperOpenRequest(risk_percent=0.25, leverage=1)
    with pytest.raises(ValidationError):
        main.PaperOpenRequest(risk_percent=1.0, leverage=1)
    with pytest.raises(ValidationError):
        main.PaperOpenRequest(risk_percent=0.25, leverage=3)
