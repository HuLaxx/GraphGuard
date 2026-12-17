/**
 * The measured synthetic-holdout results from docs/MODEL_CARD.md, for /analytics.
 * model-evidence.test.ts fails if a value here stops matching its row in the card.
 */
export const modelEvidence = {
    run: "https://github.com/HuLaxx/GraphGuard/actions/runs/43611311872",
    holdout: "144 synthetic transactions, 16 simulated positives, chronological split, seed 42",
    metrics: [
        { label: "PR-AUC", cardRow: "PR-AUC / average precision", logistic: "0.6887", xgboost: "0.7650", note: "Ranking quality on the rare class. Higher is better." },
        { label: "ROC-AUC", cardRow: "ROC-AUC", logistic: "0.9072", xgboost: "0.9409", note: "Looks flattering when fraud is rare. Read PR-AUC first." },
        { label: "Precision in the top 25", cardRow: "Precision@25", logistic: "0.52", xgboost: "0.52", note: "About half of the 25 highest scores were simulated fraud." },
        { label: "Recall at the chosen threshold", cardRow: "Recall at validation-selected threshold", logistic: "0.7500", xgboost: "0.8125", note: "Share of simulated fraud caught." },
        { label: "False positive rate", cardRow: "Realized test FPR", logistic: "6.25%", xgboost: "9.375%", note: "Misses the 5% target set on validation data." },
        { label: "Brier score", cardRow: "Brier score", logistic: "0.0824", xgboost: "0.0695", note: "Probability error. Lower is better." },
        { label: "Calibration error (10 bins)", cardRow: "Ten-bin ECE", logistic: "0.1120", xgboost: "0.0630", note: "Gap between predicted and observed rates. Lower is better." },
    ],
} as const;
