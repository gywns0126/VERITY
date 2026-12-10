# Only the committed company-overview inputs feed the private judgment worker.
# The public evidence catalog has separate consumers and keeps its failed status.
def passed_once($name):
  [.steps[] | select(.name == $name) | .conclusion] == ["success"];

.total_count == 1 and (.jobs | length) == 1 and
(.jobs[0] |
  .name == "backfill" and .status == "completed" and .conclusion == "failure" and
  passed_once("Backfill company facts") and
  passed_once("Refresh public business overviews from local raw rows") and
  passed_once("Commit") and
  ([.steps[] | select(.conclusion != "skipped" and .conclusion != "success") |
    {name, conclusion}] == [{"name":"Build path-free automatic evidence catalog","conclusion":"failure"}]))
