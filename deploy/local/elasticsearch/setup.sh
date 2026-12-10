#!/bin/sh
# One-shot: index template so single-node log indices have 0 replicas (cluster stays green).
set -eu
ES="${ES_URL:-http://elasticsearch:9200}"
curl -fsS -X PUT "$ES/_index_template/podinfo-logs" -H 'Content-Type: application/json' -d '{
  "index_patterns": ["podinfo-logs-*"],
  "priority": 100,
  "template": {
    "settings": { "number_of_shards": 1, "number_of_replicas": 0 },
    "mappings": {
      "dynamic_templates": [ { "strings": { "match_mapping_type": "string",
        "mapping": { "type": "text", "fields": { "keyword": { "type": "keyword", "ignore_above": 1024 } } } } } ],
      "properties": { "@timestamp": { "type": "date" } }
    }
  }
}'
echo
echo "es-setup: index template podinfo-logs installed"
