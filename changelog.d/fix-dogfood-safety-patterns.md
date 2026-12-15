---
category: Fixes
---

**DogfoodSafetyPolicy catches more ways to stop the proxy**: the default patterns now allow options between `docker`, `compose` and the subcommand (`docker compose -f docker-compose.yaml down`, `docker --context default compose down`), block `restart` and `docker container stop|kill|rm|restart`, split or long `rm` flags and `./` or absolute paths (`rm -r -f .env`, `rm -rf ./src/luthien_proxy`), `kill $(pgrep … luthien)`, and `luthien down` / `luthien restart`. Commands that kill whatever listens on the gateway's own port (`kill $(lsof -ti :PORT)`, `lsof … | xargs kill`, `fuser -k PORT/tcp`, `kill-port PORT`) are blocked; other ports are not. Custom `blocked_patterns` still replace the defaults.
