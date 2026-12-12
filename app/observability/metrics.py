from prometheus_client import Counter, Gauge, Histogram

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Total HTTP requests handled",
    ["method", "route", "status_code"],
)

HTTP_REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

RESEARCH_RUNS_TOTAL = Counter(
    "research_runs_total",
    "Total research runs by status",
    ["status"],
)

RESEARCH_TOKENS_TOTAL = Counter(
    "research_tokens_total",
    "Total LLM tokens consumed by provider and model",
    ["provider", "model"],
)

RESEARCH_COST_USD_TOTAL = Counter(
    "research_cost_usd_total",
    "Total USD cost accrued by provider and model",
    ["provider", "model"],
)

RESEARCH_ACTIVE_RUNS = Gauge(
    "research_active_runs",
    "Number of currently executing research workflows",
)

QUEUE_DEPTH = Gauge(
    "queue_depth",
    "Number of jobs currently queued in research:jobs stream",
)

DLQ_SIZE = Gauge(
    "dlq_size",
    "Number of failed jobs currently in research:jobs:dlq",
)

WORKER_RECLAIMS_TOTAL = Counter(
    "worker_reclaims_total",
    "Total number of abandoned jobs reclaimed by workers",
)

CIRCUIT_BREAKER_STATE = Gauge(
    "research_circuit_breaker_state",
    "Circuit breaker state per provider (0=closed, 0.5=half_open, 1=open)",
    ["provider"],
)

NODE_LATENCY = Histogram(
    "research_node_latency_seconds",
    "Latency of individual workflow nodes in seconds",
    ["node"],
    buckets=(0.01, 0.05, 0.1, 0.5, 1.0, 2.5, 5.0, 15.0, 30.0, 60.0),
)
