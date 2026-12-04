#!/bin/sh
# usage: run_pg.sh <script.py>  -> out/<script>_pg.txt, on an emptied throwaway database proto_model_reader
HERE=$(cd "$(dirname "$0")" && pwd)
docker exec local-pg psql -q -U postgres -d proto_model_reader -c "DROP SCHEMA public CASCADE" -c "CREATE SCHEMA public" >/dev/null 2>&1
OUT_SUFFIX=_pg "$HERE/run.sh" "$1" pg
