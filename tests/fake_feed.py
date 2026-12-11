"""Tiny stand-in for the DOT-NL API, used only for local testing.
Generates 6000 locations (dense around Amsterdam) and enforces the 1000-feature cap."""
import json, random, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

random.seed(1)
STEP = int(sys.argv[2]) if len(sys.argv) > 2 else 0
LOC = []
for i in range(6000):
    if i < 3500:
        lon, lat = random.uniform(4.75, 5.05), random.uniform(52.30, 52.42)
    else:
        lon, lat = random.uniform(3.4, 7.1), random.uniform(50.8, 53.5)
    fast = i % 7 == 0
    LOC.append((f"NL-TST-{i}", lon, lat, fast))

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        x0, y0, x1, y1 = map(float, q["bbox"][0].split(","))
        assert (x1 - x0) * (y1 - y0) <= 1.0001
        feats = []
        for fid, lon, lat, fast in LOC:
            if x0 <= lon <= x1 and y0 <= lat <= y1:
                n = int(fid.split("-")[-1])
                avail = (n + STEP) % 3 if n % 5 == 0 else n % 3   # every 5th changes each step
                feats.append({"type": "Feature", "id": fid,
                    "geometry": {"type": "Point", "coordinates": [lon, lat]},
                    "properties": {"address": "Teststraat 1", "last_updated": "2026-12-11T18:33:18Z",
                        "cpo_id": "TST", "operator_name": "Test", "owner_name": None, "country": "NLD",
                        "availabilities": [{"available": avail, "total": 2,
                            "connector_format": "CABLE" if fast else "SOCKET",
                            "connector_type": "IEC_62196_T2_COMBO" if fast else "IEC_62196_T2",
                            "power_max": 150000.0 if fast else 11000.0,
                            "power_type": "DC" if fast else "AC3", "tariff_ids": ["x"]}]}})
                if len(feats) >= 1000: break
        body = json.dumps({"type": "FeatureCollection", "features": feats}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(body)

ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
