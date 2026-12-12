# Prometheus Alert Rule Examples

Place these rules in your Prometheus / Alertmanager configuration (`alerts.yml`):

```yaml
groups:
  - name: research-agent-alerts
    rules:
      - alert: ResearchAgentHighHTTPErrorRate
        expr: |
          sum(rate(http_requests_total{status_code=~"5.."}[5m]))
          /
          clamp_min(sum(rate(http_requests_total[5m])), 1e-9) > 0.05
        for: 5m
        labels:
          severity: critical
        annotations:
          summary: "High 5xx error rate on research-agent API (>5%)"

      - alert: ResearchAgentQueueBacklogHigh
        expr: queue_depth > 50
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "Research job queue depth > 50 for 10 minutes"

      - alert: ResearchAgentDLQNonEmpty
        expr: dlq_size > 0
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "Dead-letter queue contains failed jobs (dlq_size > 0)"

      - alert: ResearchAgentP95NodeLatencyHigh
        expr: |
          histogram_quantile(0.95, sum(rate(research_node_latency_seconds_bucket[10m])) by (le, node)) > 45
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "p95 workflow node latency > 45s"

      - alert: ResearchAgentDailyCostSpike
        expr: sum(increase(research_cost_usd_total[24h])) > 25
        for: 5m
        labels:
          severity: critical
        annotations:
          summary: "24h LLM spend exceeded $25"
```
