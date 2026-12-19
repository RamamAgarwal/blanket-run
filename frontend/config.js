// Where the API lives. On a laptop, SAM (port 3000) serves it beside the page, and
// local/server.py serves it under "/api".
// After deploying, put the ApiUrl that SAM prints here instead.
const isLocal = ["localhost", "127.0.0.1"].includes(location.hostname);
window.API_BASE = isLocal
  ? (location.port === "3000" ? "" : "/api")
  : "https://rfs79fado8.execute-api.ap-south-1.amazonaws.com";
