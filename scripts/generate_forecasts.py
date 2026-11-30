# -*- coding: utf-8 -*-
"""
Gera previsões offline para todas as combinações de filtro e modelos de ML.
Saída: dashboard/public/data/forecasts.json.

Desenho (corrige a versão anterior):
- As edições do DERAL/SEAB são trimestrais (fev/mai/ago/nov) desde 2021 e
  semestrais antes. A série é posta numa grade trimestral regular e a
  previsão anda em passos de 3 meses (antes treinava em "edições" e previa
  em meses: 12 passos = 3 anos de dinâmica rotulados como 12 meses).
- Os modelos preveem a variação de log(preço) e o nível é reconstruído;
  árvores em nível nominal não extrapolam e ficavam presas abaixo do último preço.
- Métricas e intervalos vêm de backtest recursivo fora da amostra (origem
  móvel), com a persistência (naive) avaliada no mesmo holdout. Antes o
  intervalo usava resíduo in-sample (LightGBM: ±0,09 em R$ 122).

- Um modelo global por algoritmo (séries empilhadas) e regra de publicação:
  ML só sai no painel se bater a persistência na mediana do backtest.

Uso: python scripts/generate_forecasts.py
  Imprime o self-check (MAE/naive, cobertura do IC95, maior variação prevista).
"""

import json
import math
import warnings
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sklearn.ensemble import RandomForestRegressor

try:
    import xgboost as xgb
    HAS_XGB = True
except ImportError:
    HAS_XGB = False
    print("⚠️  xgboost não encontrado — modelos XGBoost serão ignorados")

try:
    import lightgbm as lgb
    HAS_LGB = True
except ImportError:
    HAS_LGB = False
    print("⚠️  lightgbm não encontrado — modelos LightGBM serão ignorados")

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_PATH = BASE_DIR / "dashboard" / "public" / "data" / "detailed.json"
OUTPUT_PATH = BASE_DIR / "dashboard" / "public" / "data" / "forecasts.json"

STEP_MONTHS = 3        # cadência atual das edições
FORECAST_MONTHS = 12   # alvo = último período disponível + 12 meses
MAX_GAP_MONTHS = 7     # lacunas maiores quebram a série (cobre a era semestral)
MAX_STALE_MONTHS = 3   # série sem a última edição (ou a anterior) é descartada
BACKTEST_ORIGINS = 6
MIN_GRID_ML = 12       # pontos na grade para publicar ML (tem backtest)
MIN_GRID_NAIVE = 8
Z95 = 1.96
ML_MODELS = ("random_forest", "xgboost", "lightgbm")


def months_between(start, end):
    sy, sm = [int(x) for x in start.split("-")]
    ey, em = [int(x) for x in end.split("-")]
    return (ey * 12 + (em - 1)) - (sy * 12 + (sm - 1))


def add_months(period, count):
    y, m = [int(x) for x in period.split("-")]
    total = (y * 12 + (m - 1)) + count
    return f"{total // 12}-{(total % 12) + 1:02d}"


def build_key(ano, regiao, categoria, subcategoria, produto):
    def val(x):
        return "*" if x is None else str(x)

    return (
        f"ano={val(ano)}|regiao={val(regiao)}|categoria={val(categoria)}"
        f"|subcategoria={val(subcategoria)}|produto={val(produto)}"
    )


def iter_keys(row):
    regiao = row.get("regiao")
    categoria = row.get("categoria")
    subcategoria = row.get("subcategoria")
    produto = row.get("produto")

    for reg_val in (regiao, None):
        yield build_key(None, reg_val, None, None, None)
        yield build_key(None, reg_val, categoria, None, None)
        yield build_key(None, reg_val, categoria, subcategoria, None)
        yield build_key(None, reg_val, categoria, subcategoria, produto)


def key_to_filters(key):
    out = {}
    for part in key.split("|"):
        k, v = part.split("=", 1)
        out[k] = None if v == "*" else v
    if out.get("ano") is not None:
        out["ano"] = int(out["ano"])
    return out


def to_quarterly_grid(periods, values):
    """Grade trimestral terminando no último período observado.

    Usa só o trecho final sem lacunas > MAX_GAP_MONTHS e interpola em log os
    pontos da grade que não coincidem com uma edição real.
    ponytail: interpolação linear em log na era semestral (pré-2021); os
    pontos sintéticos entram no treino mas nunca no holdout.
    """
    start = len(periods) - 1
    while start > 0 and months_between(periods[start - 1], periods[start]) <= MAX_GAP_MONTHS:
        start -= 1
    periods, values = periods[start:], values[start:]

    t_obs = np.array([months_between(periods[0], p) for p in periods], dtype=float)
    lv_obs = np.log(np.array(values, dtype=float))
    n = int(t_obs[-1] // STEP_MONTHS) + 1
    t_grid = t_obs[-1] - STEP_MONTHS * np.arange(n)[::-1]
    observed = set(t_obs.tolist())
    grid_periods = [add_months(periods[0], int(t)) for t in t_grid]
    lv = np.interp(t_grid, t_obs, lv_obs)
    is_real = np.array([t in observed for t in t_grid])
    return grid_periods, lv, is_real


def features_at(lv, period):
    """Features para prever lv[i] dado o histórico lv[:i] (len(lv) >= 5)."""
    d = np.diff(lv[-5:])  # últimas 4 variações trimestrais
    month = int(period.split("-")[1])
    return [
        d[-1], d[-2], d[-4],          # lags 1, 2 e 4 (um ano)
        d.mean(),                      # tendência do último ano
        lv[-1] - lv[-4:].mean(),       # desvio do nível vs média anual (reversão)
        math.sin(2 * math.pi * month / 12),
        math.cos(2 * math.pi * month / 12),
    ]


def make_model(model_id):
    if model_id == "xgboost" and HAS_XGB:
        return xgb.XGBRegressor(
            n_estimators=80, max_depth=3, learning_rate=0.08, subsample=0.8,
            colsample_bytree=0.8, objective="reg:squarederror",
            random_state=42, verbosity=0,
        )
    if model_id == "lightgbm" and HAS_LGB:
        return lgb.LGBMRegressor(
            n_estimators=80, learning_rate=0.08, num_leaves=15,
            subsample=0.8, subsample_freq=1, colsample_bytree=0.8,
            min_data_in_leaf=3, min_data_in_bin=1, random_state=42, verbosity=-1,
        )
    if model_id == "random_forest":
        return RandomForestRegressor(n_estimators=80, max_depth=6, min_samples_leaf=2, random_state=42)
    return None


def summarize(errors):
    abs_err = [abs(a - p) for _, _, a, p, *_ in errors]
    return {
        "mae": float(np.mean(abs_err)),
        "rmse": float(np.sqrt(np.mean(np.square(abs_err)))),
        "mape": float(np.mean([abs(a - p) / a for _, _, a, p, *_ in errors])),
        "n_backtest": len(errors),
    }


def sigma_per_sqrt_step(errors):
    """Desvio do erro log por sqrt(passo): sigma_h = s * sqrt(h)."""
    return float(np.sqrt(np.mean([e * e / h for h, e, *_ in errors])))


def forecast_block(log_preds, s, last_period):
    out = []
    for h, lp in enumerate(log_preds, start=1):
        half = Z95 * s * math.sqrt(h)
        out.append({
            "period": add_months(last_period, STEP_MONTHS * h),
            "value": math.exp(lp),
            "lower": math.exp(lp - half),   # intervalo em log: nunca negativo
            "upper": math.exp(lp + half),
        })
    return out


def predict_recursive(model, series, origins, horizon):
    """Previsão recursiva em lote: série s parte do índice origins[s] (log)."""
    hists = [list(s["lv"][:o + 1]) for s, o in zip(series, origins)]
    out = [[] for _ in series]
    for step in range(1, horizon + 1):
        X = [features_at(np.array(h), add_months(s["periods"][o], STEP_MONTHS * step))
             for s, o, h in zip(series, origins, hists)]
        deltas = model.predict(np.array(X)) if model is not None else np.zeros(len(X))
        for h, o_list, dlt in zip(hists, out, deltas):
            h.append(h[-1] + float(dlt))
            o_list.append(h[-1])
    return out


def pooled_rows(series, until=None):
    """Modelo global: linhas de todas as séries empilhadas (log-diff não tem escala).

    Com <= 30 pontos por série, um modelo por série decorava o boom de
    2020-2022 e a recursão o realimentava (+79% em um ano numa série estável).
    """
    X, y = [], []
    for s in series:
        for i in range(5, len(s["lv"])):
            if until is None or s["periods"][i] <= until:
                X.append(features_at(s["lv"][:i], s["periods"][i]))
                y.append(s["lv"][i] - s["lv"][i - 1])
    return np.array(X), np.array(y)


def fit_global(model_id, series, until=None):
    if model_id == "naive":
        return None
    model = make_model(model_id)
    if model is None:
        raise RuntimeError(f"{model_id} indisponível")
    X, y = pooled_rows(series, until)
    model.fit(X, y)
    return model


def backtest_global(model_id, series, last_global, horizon):
    """Origem móvel por data: treina só com alvos <= origem, prevê 4 passos.

    Retorna {índice_da_série: [(h, erro_log, real, previsto, idade_da_origem)]}.
    """
    errors = defaultdict(list)
    for age in range(BACKTEST_ORIGINS, 0, -1):
        origin_period = add_months(last_global, -STEP_MONTHS * age)
        idx, origins = [], []
        for n, s in enumerate(series):
            if origin_period in s["pos"] and s["pos"][origin_period] >= 5:
                idx.append(n)
                origins.append(s["pos"][origin_period])
        if not idx:
            continue
        model = fit_global(model_id, series, origin_period)
        preds = predict_recursive(model, [series[n] for n in idx], origins, horizon)
        for n, o, pr in zip(idx, origins, preds):
            s = series[n]
            for h, p in enumerate(pr, start=1):
                if o + h < len(s["lv"]) and s["real"][o + h]:
                    a = s["lv"][o + h]
                    errors[n].append((h, a - p, math.exp(a), math.exp(p), age))
    return errors


def evaluate(errs, series, final_preds):
    """Self-check impresso a cada execução; decide quais modelos publicar.

    Regra fixada antes de ver resultados: modelo de ML só é publicado se a
    mediana de MAE/MAE-naive entre as séries for < 1 no backtest.
    """
    naive_mae = {n: summarize(e)["mae"] for n, e in errs["naive"].items()}
    publish = {"naive"}
    medians, coverage = {}, {}
    print(f"{'modelo':<14}{'séries':>7}{'MAE/naive med':>15}{'p95':>8}{'bate naive':>12}"
          f"{'cobert. IC95':>14}{'|var 4 passos| p95':>17}{'máx':>8}")
    for m, per in errs.items():
        ratios = [summarize(e)["mae"] / naive_mae[n] for n, e in per.items()
                  if naive_mae.get(n, 0) > 0]
        hit = tot = 0
        for e in per.values():
            calib = [x for x in e if x[4] > 2]
            if calib:
                sg = sigma_per_sqrt_step(calib)
                for h, err, _, _, age in e:
                    if age <= 2:
                        hit += abs(err) <= Z95 * sg * math.sqrt(h)
                        tot += 1
        moves = [abs(math.exp(final_preds[m][n][3] - s["lv"][-1]) - 1)
                 for n, s in enumerate(series) if len(final_preds[m][n]) >= 4]
        med = float(np.median(ratios)) if ratios else float("nan")
        print(f"{m:<14}{len(ratios):>7}{med:>15.3f}{np.percentile(ratios, 95):>8.2f}"
              f"{np.mean(np.array(ratios) < 1):>12.0%}{(hit / tot if tot else float('nan')):>14.0%}"
              f"{np.percentile(moves, 95):>17.0%}{max(moves):>8.0%}")
        medians[m] = round(med, 3)
        coverage[m] = round(hit / tot, 3) if tot else None
        if m != "naive" and med < 1:
            publish.add(m)
        if m == "naive":
            assert all(abs(r - 1) < 1e-9 for r in ratios), "naive deveria ter razão 1"
    assert naive_mae, "backtest não avaliou nenhuma série"
    return publish, medians, coverage


def build_series(data, last_global):
    series, skipped = [], 0
    for key, periods, values in load_series(data):
        if months_between(periods[-1], last_global) > MAX_STALE_MONTHS:
            skipped += 1
            continue
        gp, lv, real = to_quarterly_grid(periods, values)
        if len(lv) >= MIN_GRID_NAIVE:
            series.append({"key": key, "periods": gp, "lv": lv, "real": real,
                           "pos": {p: i for i, p in enumerate(gp)}})
    return series, skipped


def load_series(data):
    acc = {}
    for row in data:
        period = row.get("periodo")
        if not period or not row.get("preco") or row["preco"] <= 0:
            continue
        for key in iter_keys(row):
            cell = acc.setdefault(key, defaultdict(lambda: [0.0, 0]))[period]
            cell[0] += float(row["preco"])
            cell[1] += 1
    for key, per in acc.items():
        items = sorted(per.items())
        yield key, [p for p, _ in items], [v / c for _, (v, c) in items]


def main():
    if not DATA_PATH.exists():
        raise SystemExit(f"Missing data file: {DATA_PATH}")
    with DATA_PATH.open("r", encoding="utf-8") as f:
        data = json.load(f)
    warnings.filterwarnings("ignore", message="X does not have valid feature names*")

    last_global = max(row["periodo"] for row in data if row.get("periodo"))
    target_period = add_months(last_global, FORECAST_MONTHS)
    series, skipped = build_series(data, last_global)
    horizon_bt = FORECAST_MONTHS // STEP_MONTHS
    horizons = [months_between(s["periods"][-1], target_period) // STEP_MONTHS for s in series]
    max_h = max(horizons)

    model_ids = ("naive",) + tuple(m for m in ML_MODELS if make_model(m) is not None)
    errs, final_preds = {}, {}
    for m in model_ids:
        errs[m] = backtest_global(m, series, last_global, horizon_bt)
        model = fit_global(m, series)
        final_preds[m] = predict_recursive(model, series, [len(s["lv"]) - 1 for s in series], max_h)
    publish, medians, coverage = evaluate(errs, series, final_preds)
    print(f"Publicados: {sorted(publish)}")

    output = {
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "last_data_period": last_global,
            "target_period": target_period,
            "step_months": STEP_MONTHS,
            "metrics_method": "backtest recursivo fora da amostra, origem móvel, modelo global",
            # MAE do modelo / MAE da persistência (mediana entre séries); >= 1 não é publicado
            "backtest_mae_ratio": medians,
            "published_models": sorted(publish),
            # fração dos erros fora da amostra dentro da faixa nominal de 95%
            "backtest_coverage": coverage,
            "models": {
                "xgboost": {"label": "XGBoost"},
                "lightgbm": {"label": "LightGBM"},
                "random_forest": {"label": "Random Forest"},
                "naive": {"label": "Persistencia"},
            },
        },
        "series": {},
    }
    # Série de preço constante no backtest teria faixa de largura zero (certeza
    # falsa); usa como piso a mediana das sigmas das demais séries.
    sigma_floor = {m: float(np.median([sigma_per_sqrt_step(e) for e in errs[m].values() if e] or [0.0]))
                   for m in model_ids}
    for n, (s, h) in enumerate(zip(series, horizons)):
        models = {}
        for m in model_ids:
            if m not in publish or (m != "naive" and len(s["lv"]) < MIN_GRID_ML):
                continue
            e = errs[m].get(n)
            metrics = summarize(e) if e else {"mae": None, "rmse": None, "mape": None, "n_backtest": 0}
            sg = max(sigma_per_sqrt_step(e) if e else 0.0, sigma_floor[m])
            models[m] = {"forecast": forecast_block(final_preds[m][n][:h], sg, s["periods"][-1]),
                         "metrics": metrics}
        output["series"][s["key"]] = {
            "filters": key_to_filters(s["key"]),
            "last_period": s["periods"][-1],
            "forecast_end": add_months(s["periods"][-1], STEP_MONTHS * h),
            "models": models,
        }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_PATH.open("w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False)
    print(f"Wrote {OUTPUT_PATH} with {len(output['series'])} series ({skipped} descontinuadas ignoradas)")


if __name__ == "__main__":
    main()
