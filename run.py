#!/usr/bin/env python3
"""Run scraper + dashboard. Usage: python run.py"""
import subprocess, sys, json
from pathlib import Path
DIR = Path(__file__).parent
def main():
    cfg = json.loads((DIR / "config.json").read_text(encoding="utf-8"))
    procs = []
    try:
        srv = subprocess.Popen([sys.executable, DIR / "server.py"],
                               cwd=DIR, stdout=sys.stdout, stderr=sys.stderr)
        procs.append(srv)
        print(f"✓ Dashboard → http://localhost:{cfg.get('dashboard_port', 8081)}")
        scr = subprocess.Popen([sys.executable, DIR / "scraper.py"],
                               cwd=DIR, stdout=sys.stdout, stderr=sys.stderr)
        procs.append(scr)
        print(f"✓ Sale scraper running (every {cfg['schedule']['interval_hours']}h)")
        print(f"  Press Ctrl+C to stop\n")
        scr.wait()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        for p in procs:
            try: p.terminate()
            except: pass
if __name__ == "__main__":
    main()
