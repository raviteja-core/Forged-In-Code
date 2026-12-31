# Redis Outage & Degraded Hot State

## Alerts Covered
- `ForgeRunApiRedisErrors` (`warning` — `sum(rate(forgerun_redis_errors_total[5m])) > 0.1` for 2m)
- `ForgeRunSchedulerRedisErrors` (`warning` — `sum(rate(forgerun_scheduler_redis_errors_total[5m])) > 0.1` for 2m)

## Impact
Redis is **not** the source of truth for ForgeRun durability (PostgreSQL and Kafka/Redpanda are authoritative). During a Redis outage:
- **API:** Rate limiting, hot cache lookups, or ephemeral state operations fail/degrade (`forgerun_redis_errors_total{operation}`).
- **Scheduler:** Hot quota/queue-depth sync fails and **degrades safely to in-memory local state** (`forgerun_scheduler_redis_errors_total`). Multi-instance global fairness coordination becomes less accurate until Redis recovers.

## Triage Commands
```bash
# 1. Check Redis container / pod health and ping
docker exec forgerun-redis redis-cli ping
docker exec forgerun-redis redis-cli info memory | head -n 20
docker exec forgerun-redis redis-cli info clients | head -n 15
# Or in Kubernetes:
# kubectl -n forge-data get pods -l app=redis -o wide
# kubectl -n forge-data exec -it redis-0 -- redis-cli ping

# 2. Check app-side Redis error rates by operation
curl -s http://localhost:8000/metrics | grep '^forgerun_redis_errors_total'
curl -s http://localhost:9100/metrics | grep '^forgerun_scheduler_redis_errors_total'

# 3. Check network reachability & logs
kubectl -n forge-control logs -l app=forgerun-api --tail=100 | grep -i redis
kubectl -n forge-control logs -l app=forgerun-scheduler --tail=100 | grep -i redis
```

## Root-Cause Checklist
- [ ] **Redis pod/container down or restarting:** Check OOMKill, disk persistence errors (`RDB`/`AOF`), or node failure.
- [ ] **Memory exhaustion (`maxmemory` reached):** Check `used_memory_human` vs `maxmemory_human` and `evicted_keys` in `redis-cli info`.
- [ ] **Connection pool exhaustion:** `connected_clients` near `maxclients`.
- [ ] **Network policy / DNS block:** Verify `forge-control` NetworkPolicy permits egress TCP `6379` to `forge-data`.
- [ ] **Auth / credential mismatch:** `WRONGPASS` or `NOAUTH` errors in API/scheduler logs after secret rotation.

## Mitigation
1. **If Redis is down:** Restart/recover the Redis pod or failover to standby replica; confirm `redis-cli ping` returns `PONG`.
2. **If Redis is at `maxmemory`:**
   - Do **not** run `FLUSHALL` blindly while live rate-limit/idempotency keys exist unless explicitly approved by the incident lead.
   - Inspect key prefixes (`redis-cli --scan --count 100 | cut -d: -f1 | sort | uniq -c`) to identify runaway TTL-less keys.
   - Increase memory limit or apply proper eviction policy (`volatile-ttl` / `allkeys-lru` appropriate for cache/hot-state keys).
3. **Verify API fails safely:**
   - Monitor Grafana `ForgeRun Security & Sandbox Isolation` dashboard during Redis degradation to ensure rate-limit bypass does not allow abuse.
4. **Once Redis recovers:**
   - Scheduler automatically resumes hot-state sync on subsequent operations; verify `forgerun_scheduler_redis_errors_total` stops increasing. Restart scheduler only if persistent stale connection errors remain.

## Verification
- `redis-cli ping` returns `PONG`.
- `rate(forgerun_redis_errors_total[5m]) == 0` and `rate(forgerun_scheduler_redis_errors_total[5m]) == 0`.
- `ForgeRunApiRedisErrors` and `ForgeRunSchedulerRedisErrors` resolve.
- End-to-end submission canary completes with expected verdict.

## Escalation Criteria
- Redis remains unreachable for > 10 minutes.
- API 5xx ratio rises above `5%` because of Redis dependency errors (also check [deployment-rollback.md](deployment-rollback.md) if tied to a release).

## Post-Incident Actions
- Deploy `redis_exporter` (`:9121`) if engine-level visibility (`used_memory`, `evicted_keys`, `connected_clients`) is missing in Prometheus (noted on Grafana dashboard `ForgeRun PostgreSQL & Redis`).
- Review API fail-open vs fail-closed behavior for each Redis `operation` label.
- Ensure every non-permanent Redis key sets an explicit TTL.
