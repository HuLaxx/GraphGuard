"""Feature contract of the legacy scoring API (``ml/serving/api.py``).

Kept in a dependency-free module so the synthetic model trainer and the tests
can share it without importing FastAPI, Redis or Feast.
"""

DEFAULT_FEATURE_ORDER = [
    # Temporal features
    'txn_count_1h', 'txn_count_24h', 'txn_count_7d',
    'amount_sum_1h', 'amount_sum_24h',
    'amount_mean_7d', 'amount_std_7d',
    'amount_zscore', 'time_since_last_txn',
    'hour_of_day', 'day_of_week',
    # Device features
    'device_age_days', 'device_user_count',
    'is_new_device', 'is_shared_device',
    # Merchant features
    'merchant_avg_amount', 'merchant_fraud_rate',
    'amount_vs_merchant_avg',
    # User features
    'user_total_txn_count', 'user_avg_amount',
    'user_unique_merchants', 'user_unique_devices',
    # Graph features
    'pagerank', 'community_id', 'betweenness',
    'degree', 'out_degree', 'in_degree',
    # Velocity features
    'rapid_fire_flag', 'high_value_flag', 'amount_pct_of_daily'
]

TRANSACTION_FEATURES = {
    'txn_count_1h', 'txn_count_24h', 'txn_count_7d',
    'amount_sum_1h', 'amount_sum_24h',
    'amount_mean_7d', 'amount_std_7d',
    'amount_zscore', 'time_since_last_txn',
    'hour_of_day', 'day_of_week',
    'device_age_days', 'device_user_count',
    'is_new_device', 'is_shared_device',
    'merchant_avg_amount', 'merchant_fraud_rate',
    'amount_vs_merchant_avg',
    'user_total_txn_count', 'user_avg_amount',
    'user_unique_merchants', 'user_unique_devices',
    'rapid_fire_flag', 'high_value_flag', 'amount_pct_of_daily'
}

GRAPH_FEATURES = {
    'pagerank', 'community_id', 'betweenness',
    'degree', 'out_degree', 'in_degree'
}

RUNTIME_FEATURES = {'amount'}
