# tactical

Daemon + CLI for managing the daily tactical webpage (formerly the
[daily_tactical_server](https://github.com/goromal/daily_tactical_server) repo).

- `tacticald` serves the gRPC `aapis.tactical.v1.TacticalService` and the Flask
  dashboard under `/tactical/`.
- `tactical` is the CLI that pushes the daily journal / quote / vocab / wiki
  components to the daemon.

Run `./test.sh` for a throwaway local instance on port 4455.
