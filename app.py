import logging
import os
from flask import Flask, render_template, request, jsonify
from dotenv import load_dotenv
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

load_dotenv()

app = Flask(__name__)

# In-memory regulation cache — avoids re-fetching on every request
_regulation_cache = {}

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://"
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# One generic client message per failure class. Upstream error text is logged,
# never returned — a 401 from the model provider used to be echoed verbatim to
# the browser. Every entry carries a real HTTP status: returning 200 with an
# {"error": ...} body made every failure look like success to any uptime check.
ERROR_RESPONSES = {
    "bad_request": (400, "Check the submitted data and try again."),
    "regulation": (502, "Could not load the regulation text. Please try again shortly."),
    "upstream_api": (502, "The analysis service is unavailable right now. Please try again shortly."),
    "bad_response": (502, "The analysis service returned an unusable response. Please try again."),
    "unknown": (500, "Something went wrong. Please try again."),
}


def fail(kind, detail, message=None):
    """Log the real reason, return a safe one.

    `message` is only passed for input errors, where the specifics describe the
    caller's own request and so leak nothing about the server.
    """
    status, generic = ERROR_RESPONSES.get(kind, ERROR_RESPONSES["unknown"])
    logger.error("[%s] %s", kind, detail)
    return jsonify({"error": message or generic}), status


def load_regulation(regulation_key, get_regulation_text):
    """Cache successes only. Caching a failed fetch pinned a transient outage
    for the life of the process — every later request read the poisoned entry.
    """
    regulation = _regulation_cache.get(regulation_key)
    if regulation:
        return regulation
    regulation = get_regulation_text(regulation_key)
    if regulation:
        _regulation_cache[regulation_key] = regulation
    return regulation


@app.errorhandler(429)
def rate_limit_exceeded(e):
    return jsonify({"error": "Rate limit reached — maximum 5 analyses per hour per IP. Please try again later."}), 429


REGULATIONS_META = {
    "HIPAA": "HIPAA — Health Insurance Portability and Accountability Act",
    "FDA_Software": "FDA Software as a Medical Device (SaMD) — 21 CFR Part 820",
    "GDPR_Health": "GDPR — Health Data Protection (Article 9)",
    "21_CFR_880": "21 CFR Part 880 — General Hospital and Personal Use Devices",
}


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/regulations')
def get_regulations():
    return jsonify({
        "regulations": [
            {"key": key, "title": title}
            for key, title in REGULATIONS_META.items()
        ]
    })


@app.route('/api/analyze', methods=['POST'])
@limiter.limit("5 per hour")
def analyze_application():
    from agents.regulation_fetcher import get_regulation_text
    from agents.compliance_analyst import analyze_compliance

    try:
        data = request.get_json(silent=True) or {}
        product = data.get('application', {})
        regulation_key = data.get('regulation', '')

        if not product or not regulation_key:
            return fail("bad_request", "missing application data or regulation",
                        "Missing application data or regulation.")

        if regulation_key not in REGULATIONS_META:
            return fail("bad_request", "unknown regulation key: %r" % regulation_key,
                        "Unknown regulation.")

        regulation = load_regulation(regulation_key, get_regulation_text)
        if not regulation:
            return fail("regulation",
                        "get_regulation_text returned nothing for %s" % regulation_key)

        result = analyze_compliance(product, regulation)

        if not result["success"]:
            return fail(result.get("error_type", "unknown"), result["error"])

        return jsonify({
            "regulation_key": regulation_key,
            "regulation_title": regulation["title"],
            "regulation_source": regulation["source"],
            "regulation_live": regulation["live"],
            "application": product,
            "analysis": result["data"]
        })

    except Exception as e:
        return fail("unknown", "/api/analyze: %r" % e)


@app.route('/api/compare', methods=['POST'])
@limiter.limit("5 per hour")
def compare_sops():
    from agents.regulation_fetcher import get_regulation_text
    from agents.sop_analyst import analyze_sop
    from agents.sop_generator import generate_proposed_sop

    try:
        data = request.get_json(silent=True) or {}
        sop1_text = data.get('sop1', '').strip()
        sop2_text = data.get('sop2', '').strip()
        regulation_key = data.get('regulation', '')

        if not sop1_text or not sop2_text or not regulation_key:
            return fail("bad_request", "missing sop1, sop2 or regulation",
                        "Missing SOP 1, SOP 2, or regulation.")

        if regulation_key not in REGULATIONS_META:
            return fail("bad_request", "unknown regulation key: %r" % regulation_key,
                        "Unknown regulation.")

        regulation = load_regulation(regulation_key, get_regulation_text)
        if not regulation:
            return fail("regulation",
                        "get_regulation_text returned nothing for %s" % regulation_key)

        result1 = analyze_sop(sop1_text, regulation)
        result2 = analyze_sop(sop2_text, regulation)

        if not result1["success"]:
            return fail(result1.get("error_type", "unknown"), "SOP1: %s" % result1["error"])
        if not result2["success"]:
            return fail(result2.get("error_type", "unknown"), "SOP2: %s" % result2["error"])

        gaps1 = result1["data"].get("top_gaps", [])
        gaps2 = result2["data"].get("top_gaps", [])

        proposed = generate_proposed_sop(regulation, gaps1, gaps2)
        if not proposed["success"]:
            return fail(proposed.get("error_type", "unknown"),
                        "SOP generation: %s" % proposed["error"])

        return jsonify({
            "regulation_key": regulation_key,
            "regulation_title": regulation["title"],
            "regulation_source": regulation["source"],
            "regulation_live": regulation["live"],
            "sop1": result1["data"],
            "sop2": result2["data"],
            "proposed_sop": proposed["data"]
        })

    except Exception as e:
        return fail("unknown", "/api/compare: %r" % e)


if __name__ == '__main__':
    debug = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'
    app.run(debug=debug, port=5001)
