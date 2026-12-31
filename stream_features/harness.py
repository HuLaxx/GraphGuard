"""Helpers shared by the unit tests and the Kafka acceptance run."""
from __future__ import annotations

import zlib
from datetime import datetime, timezone

from stream_features.oracle import RawRecord
from stream_features.synthetic import SyntheticRecord, json_bytes


def partition_for(key: str, partitions: int) -> int:
    return zlib.crc32(key.encode()) % partitions


def assign_offsets(phases: list[list[SyntheticRecord]], encode=json_bytes, topic: str = "transactions.features",
                   partitions: int = 3) -> list[list[RawRecord]]:
    """Give each record a partition and a per-partition offset, as a Kafka broker would."""
    next_offset = [0] * partitions
    out = []
    for phase in phases:
        raws = []
        for record in phase:
            part = partition_for(record.key, partitions)
            raws.append(RawRecord(topic, part, next_offset[part], record.kafka_ms, encode(record)))
            next_offset[part] += 1
        out.append(raws)
    return out


def write_parquet_phase(spark, path: str, raws: list[RawRecord]) -> None:
    """Append one phase as Parquet with Kafka's source columns; the streaming file source picks it up."""
    from stream_features.job import kafka_like_schema

    rows = [(r.topic, r.partition, r.offset, datetime.fromtimestamp(r.kafka_ms / 1000, tz=timezone.utc), r.value)
            for r in raws]
    spark.createDataFrame(rows, kafka_like_schema()).coalesce(1).write.mode("append").parquet(path)
