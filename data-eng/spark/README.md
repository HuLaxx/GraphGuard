# Spark Jobs

Feature engineering with PySpark.

## Files
- `feature_engineering.py`: a batch job for 200+ ML training features, written to the spec. **It has not been run
  or tested in CI.** Treat it as a design sketch.

## Verified streaming path

The Spark code that is tested and run in CI is the Structured Streaming job in
[`stream_features/`](../../stream_features). It reads Kafka Avro, applies event-time watermarks, handles late
data, and writes to an exactly-once Postgres sink. See [docs/STREAMING_FEATURES.md](../../docs/STREAMING_FEATURES.md).

## Reference
See [Specification.md Lines 959-1015](../../Specification.md) for Task 1.5 implementation.
