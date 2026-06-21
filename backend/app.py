from flask import Flask, request, jsonify
from flask_cors import CORS
import torch
import pandas as pd
import numpy as np
import datetime
import logging
import io
import re
import openpyxl
import xlrd
from model_definition import ECGNet12

app = Flask(__name__)
CORS(app)
app.logger.setLevel(logging.INFO)

MODEL_STATE_DICT_PATH = 'models/ecgnet_final.pt'
device = torch.device('cpu')
app.logger.info(f"--- Using device: {device} ---")

pytorch_model = None
try:
    pytorch_model = ECGNet12()
    pytorch_model.load_state_dict(torch.load(MODEL_STATE_DICT_PATH, map_location=device))
    pytorch_model.to(device)
    pytorch_model.eval()
    app.logger.info(f"--- PyTorch model loaded successfully from {MODEL_STATE_DICT_PATH} ---")
except FileNotFoundError:
    app.logger.error(f"--- FATAL ERROR: Model file not found at {MODEL_STATE_DICT_PATH}. ---")
except Exception as e:
    app.logger.error(f"--- FATAL ERROR loading PyTorch model: {e} ---", exc_info=True)

N_TIMESTEPS = 5000
N_CHANNELS = 12

EXPECTED_HEADERS = set(['i', 'ii', 'iii', 'avr', 'avl', 'avf',
                        'v1', 'v2', 'v3', 'v4', 'v5', 'v6'])
_CANONICAL = ['i','ii','iii','avr','avl','avf','v1','v2','v3','v4','v5','v6']
_CANONICAL_SET = set(_CANONICAL)

def preprocess_for_inference(df):
    df_numeric = df.apply(pd.to_numeric, errors='coerce')
    df_numeric.dropna(how='all', inplace=True)
    if df_numeric.shape[1] < N_CHANNELS:
        raise ValueError(f"Insufficient numeric data after cleaning. Expected at least {N_CHANNELS} columns of ECG data, found {df_numeric.shape[1]}.")
    raw_data = df_numeric.values.astype(np.float32)
    if np.isnan(raw_data).any():
        app.logger.warning("--- NaN values found in data, attempting to fill with 0 ---")
        raw_data = np.nan_to_num(raw_data, nan=0.0)
    processed_data = raw_data / 1000.0
    mean_per_lead = np.mean(processed_data, axis=0)
    std_per_lead = np.std(processed_data, axis=0)
    normalized_data = (processed_data - mean_per_lead) / (std_per_lead + 1e-8)
    if normalized_data.shape[0] > N_TIMESTEPS:
        normalized_data = normalized_data[:N_TIMESTEPS, :]
    elif normalized_data.shape[0] < N_TIMESTEPS:
        pad = np.zeros((N_TIMESTEPS - normalized_data.shape[0], N_CHANNELS), dtype=np.float32)
        normalized_data = np.concatenate((normalized_data, pad), axis=0)
    final_array = normalized_data.T
    final_array = np.expand_dims(final_array, axis=0)
    return final_array

def _normalize_colname(x):
    s = str(x).lower()
    s = re.sub(r'[^a-z0-9]', '', s)
    return s

def _is_index_like(series):
    s = series.dropna()
    if s.size < 5:
        return False
    vals = s.values
    try:
        pd.to_datetime(s)
        return True
    except Exception:
        pass
    try:
        is_int_like = np.allclose(np.mod(vals.astype(np.float64), 1), 0, atol=1e-6)
    except Exception:
        is_int_like = False
    if is_int_like:
        diffs = np.diff(vals.astype(np.float64))
        if diffs.size > 0 and np.allclose(diffs, diffs[0], rtol=1e-3, atol=1e-6):
            return True
    try:
        if float(np.nanstd(vals.astype(np.float64))) < 1e-6:
            return True
    except Exception:
        pass
    return False

def select_ecg_columns(df):
    cols = list(df.columns)
    normalized = {col: _normalize_colname(col) for col in cols}
    matched = {}
    for col, norm in normalized.items():
        if norm in _CANONICAL_SET and norm not in matched:
            matched[norm] = col
    if len(matched) >= 12:
        ordered_cols = [matched[k] for k in _CANONICAL]
        app.logger.info(f"--- select_ecg_columns: matched header leads, using columns: {ordered_cols} ---")
        return df[ordered_cols]
    numeric_df = df.copy().apply(pd.to_numeric, errors='coerce')
    numeric_df.dropna(axis=0, how='all', inplace=True)
    num_cols = numeric_df.select_dtypes(include=[np.number])
    if num_cols.shape[1] < 12:
        raise ValueError(f"Could not find 12 numeric ECG columns. Found {num_cols.shape[1]} numeric columns.")
    candidates = num_cols.copy()
    for c in list(candidates.columns):
        try:
            if _is_index_like(candidates[c]):
                app.logger.info(f"--- select_ecg_columns: dropping index-like column: {c} ---")
                candidates.drop(columns=[c], inplace=True)
        except Exception:
            continue
    if candidates.shape[1] >= 12:
        var = candidates.var(axis=0).sort_values(ascending=False)
        selected = var.index[:12].tolist()
        app.logger.info(f"--- select_ecg_columns: selected by variance: {selected} ---")
        return df[selected]
    var_all = num_cols.var(axis=0).sort_values(ascending=False)
    selected = var_all.index[:12].tolist()
    app.logger.info(f"--- select_ecg_columns: fallback selected by variance from all numeric: {selected} ---")
    return df[selected]

def detect_header_row_in_csv_text(text, max_lines=50):
    lines = text.splitlines()
    for i, line in enumerate(lines[:max_lines]):
        for sep in [',', '\t', ';', '|']:
            parts = [p.strip().lower() for p in line.split(sep) if p is not None]
            if not parts or len(parts) < 3:
                continue
            partset = set(parts)
            matches = partset.intersection(EXPECTED_HEADERS)
            if len(matches) >= 6:
                app.logger.info(f"--- CSV header-like row detected at index {i} using sep '{sep}'. Matches: {matches} ---")
                return i
    app.logger.info("--- No CSV header-like row detected in first lines ---")
    return None

def read_csv_bytes_safe(byte_content):
    text = byte_content.decode('utf-8', errors='replace')
    header_idx = detect_header_row_in_csv_text(text, max_lines=50)
    try:
        if header_idx is not None:
            df = pd.read_csv(io.StringIO(text), header=header_idx)
        else:
            df = pd.read_csv(io.StringIO(text), header=0)
    except Exception as e:
        app.logger.warning(f"--- pd.read_csv(header={header_idx}) failed: {e} -- trying header=None fallback ---")
        try:
            df = pd.read_csv(io.StringIO(text), header=None)
        except Exception as e2:
            app.logger.error(f"--- pd.read_csv fallback also failed: {e2} ---")
            raise
    return df

def read_excel_bytes_safe(byte_content, engine):
    header_idx = None
    try:
        peek = pd.read_excel(io.BytesIO(byte_content), engine=engine, header=None, nrows=30)
    except Exception as e:
        app.logger.warning(f"--- Could not peek into excel file: {e}. Defaulting to header=0 read ---")
        peek = None
    if peek is not None:
        for i, row in peek.iterrows():
            try:
                row_values = set(str(val).lower().strip() for val in row.values if pd.notna(val))
                matches = row_values.intersection(EXPECTED_HEADERS)
                if len(matches) >= 6:
                    header_idx = int(i)
                    app.logger.info(f"--- Found excel header row at index: {header_idx} ---")
                    break
            except Exception:
                continue
    try:
        if header_idx is not None:
            df = pd.read_excel(io.BytesIO(byte_content), engine=engine, header=header_idx)
        else:
            df = pd.read_excel(io.BytesIO(byte_content), engine=engine, header=0)
    except Exception as e:
        app.logger.warning(f"--- pd.read_excel(header={header_idx}) failed: {e} -- trying header=None fallback ---")
        try:
            df = pd.read_excel(io.BytesIO(byte_content), engine=engine, header=None)
        except Exception as e2:
            app.logger.error(f"--- pd.read_excel fallback also failed: {e2} ---")
            raise
    return df

@app.route('/')
def home():
    timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return "PyTorch ECG Atrial Fibrillation Detection API is running!", 200

@app.route('/healthz')
def healthz():
    if pytorch_model is not None:
        return jsonify(status="healthy", model_loaded=True), 200
    else:
        return jsonify(status="unhealthy", model_loaded=False, message="Model not loaded"), 503

@app.route('/predict', methods=['POST'])
def predict():
    if pytorch_model is None:
        return jsonify({'error': 'Model not loaded. Backend issue.'}), 503
    if 'ecg_file' not in request.files:
        return jsonify({'error': 'No file part in the request. Send \"ecg_file\".'}), 400
    file = request.files['ecg_file']
    if file.filename == '':
        return jsonify({'error': 'No selected file.'}), 400
    filename = file.filename.lower()
    try:
        file_bytes = file.read()
        if not file_bytes:
            return jsonify({'error': 'Uploaded file is empty.'}), 400
        if filename.endswith('.csv'):
            df = read_csv_bytes_safe(file_bytes)
        elif filename.endswith('.xlsx'):
            df = read_excel_bytes_safe(file_bytes, engine='openpyxl')
        elif filename.endswith('.xls'):
            df = read_excel_bytes_safe(file_bytes, engine='xlrd')
        else:
            return jsonify({'error': 'Invalid file type. Please upload a .csv, .xls, or .xlsx file.'}), 400
        df.dropna(how='all', inplace=True)
        df_ecg = select_ecg_columns(df)
        processed_data_np = preprocess_for_inference(df_ecg)
        input_tensor = torch.from_numpy(processed_data_np).float().to(device)
        with torch.no_grad():
            output_logits = pytorch_model(input_tensor)
            probabilities = torch.sigmoid(output_logits)
        afib_probability = float(probabilities[0].item())
        threshold = 0.5
        if afib_probability >= threshold:
            prediction_label = "Atrial Fibrillation Potentially Detected"
        else:
            prediction_label = "Normal Sinus Rhythm Likely"
        return jsonify({
            'prediction_label': prediction_label,
            'probability_afib': afib_probability,
            'threshold_used': threshold
        })
    except ValueError as ve:
        app.logger.error(f"--- Validation error during prediction: {ve} ---")
        return jsonify({'error': str(ve)}), 400
    except Exception as e:
        app.logger.error(f"--- ERROR: Unexpected error during prediction: {e} ---", exc_info=True)
        return jsonify({'error': 'An unexpected server error occurred.'}), 500

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    app.run(debug=True, host='0.0.0.0', port=5001)
