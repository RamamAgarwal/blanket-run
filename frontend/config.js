// Where the API lives. On a laptop, SAM (port 3000) serves it beside the page, and
// local/server.py serves it under "/api".
// After deploying, put the ApiUrl that SAM prints here instead.
window.API_BASE = location.port === "3000" ? "" : "/api";
