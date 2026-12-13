# Azure Monitor sample alerts

Sample bodies in Azure Monitor's common alert schema, used by
`tests/test_azure_monitor_intake.py`. They follow the samples in
Microsoft's documentation ("Common alert schema for Azure Monitor
alerts" and "Samples of Azure Monitor alert payloads"), with the
subscription ID replaced by zeros and the log search alert pointed
at a made-up `checkout` service. None of them was recorded from a
real action group.

- `metric_alert_fired.json`, `metric_alert_resolved.json`: one
  static-threshold metric alert on a VM, firing and then resolved
  (same `alertId`).
- `log_search_alert_fired.json`: a Log Alerts V2 log search alert
  whose custom properties name the agent's target.
- `activity_log_alert_fired.json`: an Administrative activity log
  alert (a VM restart). Activity log alerts never resolve.
