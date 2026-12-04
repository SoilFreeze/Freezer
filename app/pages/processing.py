import streamlit as st
import pandas as pd
import zipfile
import time
import io
import re
from datetime import datetime
from google.cloud import bigquery
from openpyxl.utils import get_column_letter
from openpyxl.styles import Font, PatternFill, Alignment

# Import your custom app modules
from app.data.processor import get_bq_client
from app.utils.config import PROJECT_ID, DATASET_ID, NODE_REGISTRY_TABLE, MASTER_VIEW


# =============================================================================
# HELPER FUNCTIONS FOR FULL PROJECT EXCEL EXPORT
# =============================================================================

def natural_sort_key(text):
    """Sorts strings containing numbers logically (e.g., T1, T2, T10)."""
    return [int(c) if c.isdigit() else str(c).lower() for c in re.split(r'(\d+)', str(text))]


def sanitize_sheet_name(name, existing_names):
    """Enforces Excel's 31-character tab limit and strips forbidden characters."""
    clean = re.sub(r'[:\\/?*\[\]]', '_', str(name)).strip() or "Sheet"
    base = clean[:28]
    candidate = clean[:31]
    counter = 1
    while candidate in existing_names:
        candidate = f"{base}_{counter}"
        counter += 1
    existing_names.add(candidate)
    return candidate


def fetch_full_project_data(client, project_id, include_masked=False):
    """Pulls the entire historical dataset for a project (no 35-day cutoff)."""
    root_job_id = str(project_id).split('-')[0].strip()

    phase_sql = ""
    phase_match = re.search(r'(?i)Phase\s*(\d+)', str(project_id))
    if phase_match:
        target_phase = phase_match.group(1)
        phase_sql = f"AND TRIM(CAST(Phase AS STRING)) = '{target_phase}'"

    exclusions = ["'FALSE'", "'BADDATA'"]
    if not include_masked:
        exclusions.append("'MASKED'")
    exclusion_str = ", ".join(exclusions)

    query = f"""
        WITH ProjectAssignments AS (
            SELECT 
                NodeNum, 
                TRIM(CAST(Location AS STRING)) as Reg_Location, 
                TRIM(CAST(Bank AS STRING)) as Reg_Bank, 
                Depth as Reg_Depth, 
                Phase as Reg_Phase, 
                System as Reg_System,
                COALESCE(
                    SAFE_CAST(Start_Date AS TIMESTAMP),
                    SAFE.PARSE_TIMESTAMP('%m/%d/%Y %H:%M:%S', CAST(Start_Date AS STRING)),
                    SAFE.PARSE_TIMESTAMP('%m/%d/%Y', CAST(Start_Date AS STRING)),
                    SAFE.PARSE_TIMESTAMP('%Y-%m-%d', CAST(Start_Date AS STRING)),
                    TIMESTAMP('2000-01-01')
                ) as active_start,
                COALESCE(
                    SAFE_CAST(End_Date AS TIMESTAMP),
                    SAFE.PARSE_TIMESTAMP('%m/%d/%Y %H:%M:%S', CAST(End_Date AS STRING)),
                    SAFE.PARSE_TIMESTAMP('%m/%d/%Y', CAST(End_Date AS STRING)),
                    SAFE.PARSE_TIMESTAMP('%Y-%m-%d', CAST(End_Date AS STRING)),
                    TIMESTAMP('2099-12-31')
                ) as active_end
            FROM `{NODE_REGISTRY_TABLE}`
            WHERE TRIM(SPLIT(CAST(Project AS STRING), '-')[OFFSET(0)]) = @root_job_id
              {phase_sql}
        )
        SELECT 
            m.Project as Raw_Project_Name,
            m.NodeNum,
            m.temperature,
            m.timestamp,
            COALESCE(NULLIF(v.Reg_Location, ''), m.Location, 'Unassigned') as Location,
            COALESCE(NULLIF(v.Reg_Bank, ''), m.Bank, '—') as Bank,
            COALESCE(v.Reg_Depth, m.Depth) as Depth,
            COALESCE(NULLIF(CAST(v.Reg_Phase AS STRING), ''), m.Phase) as Phase,
            COALESCE(NULLIF(v.Reg_System, ''), m.System) as System,
            m.approval_status
        FROM `{MASTER_VIEW}` m
        INNER JOIN ProjectAssignments v 
          ON UPPER(TRIM(CAST(m.NodeNum AS STRING))) = UPPER(TRIM(CAST(v.NodeNum AS STRING)))
          AND m.timestamp >= v.active_start
          AND m.timestamp <= v.active_end
        WHERE (m.temperature >= -30.0 AND m.temperature <= 120.0)
          AND m.Project LIKE CONCAT(@root_job_id, '%')
          AND UPPER(CAST(m.Project AS STRING)) NOT LIKE '%OFFICE%'
          AND UPPER(CAST(m.Location AS STRING)) NOT LIKE '%OFFICE%'
          AND UPPER(COALESCE(CAST(m.approval_status AS STRING), 'TRUE')) NOT IN ({exclusion_str})
        ORDER BY m.timestamp ASC
    """

    job_config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("root_job_id", "STRING", root_job_id)]
    )
    return client.query(query, job_config=job_config).to_dataframe()


def build_project_closeout_excel(df, display_tz="UTC", unit_mode="Fahrenheit", resample_hourly=True):
    """Builds a formatted multi-tab Excel workbook (1 tab per Temp Pipe & Brine Bank)."""
    output = io.BytesIO()
    unit_label = "°C" if unit_mode == "Celsius" else "°F"

    work_df = df.copy()

    # 1. Convert Timezone & Temperature Units
    if work_df['timestamp'].dt.tz is None:
        work_df['timestamp'] = work_df['timestamp'].dt.tz_localize('UTC')
    work_df['timestamp'] = work_df['timestamp'].dt.tz_convert(display_tz)

    if unit_mode == "Celsius":
        work_df['temperature'] = ((work_df['temperature'] - 32.0) * 5.0 / 9.0).round(2)
    else:
        work_df['temperature'] = work_df['temperature'].round(2)

    # 2. Clean Locations & Build Column Labels
    work_df['Location'] = work_df['Location'].astype(str).str.strip()
    work_df['Bank'] = work_df['Bank'].fillna('').astype(str).str.strip()
    work_df['Depth_Num'] = pd.to_numeric(work_df['Depth'], errors='coerce')

    work_df = work_df[~work_df['Location'].str.upper().isin(['UNASSIGNED', 'NAN', 'NONE', ''])]
    work_df['Tab_Group'] = work_df['Location']

    def make_col_label(row):
        node = str(row['NodeNum']).strip()
        if pd.notnull(row['Depth_Num']):
            return f"{row['Depth_Num']:g}ft ({node})"
        elif row['Bank'] not in ['', '—', '-', 'nan', 'None']:
            return f"{row['Bank']} ({node})"
        return node

    work_df['Col_Label'] = work_df.apply(make_col_label, axis=1)
    all_tabs = sorted(work_df['Tab_Group'].unique(), key=natural_sort_key)

    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        used_sheet_names = set()

        # TAB 1: PROJECT SUMMARY
        summary_rows = []
        for tab_name in all_tabs:
            sub = work_df[work_df['Tab_Group'] == tab_name]
            summary_rows.append({
                "Tab / Location": tab_name,
                "Sensors Count": sub['NodeNum'].nunique(),
                "First Reading": sub['timestamp'].min().strftime('%Y-%m-%d %H:%M'),
                "Last Reading": sub['timestamp'].max().strftime('%Y-%m-%d %H:%M'),
                f"Min Temp ({unit_label})": sub['temperature'].min(),
                f"Max Temp ({unit_label})": sub['temperature'].max(),
                f"Avg Temp ({unit_label})": round(sub['temperature'].mean(), 2),
                "Total Data Points": len(sub)
            })
        summary_sheet = sanitize_sheet_name("Project Summary", used_sheet_names)
        pd.DataFrame(summary_rows).to_excel(writer, sheet_name=summary_sheet, index=False)

        # INDIVIDUAL TABS: ONE PER TEMP PIPE / BANK
        for tab_name in all_tabs:
            tab_df = work_df[work_df['Tab_Group'] == tab_name].copy()
            if tab_df.empty:
                continue

            # Order columns by Depth first (Temp Pipes), then naturally (Banks)
            col_order_meta = tab_df[['Col_Label', 'Depth_Num']].drop_duplicates(subset=['Col_Label']).copy()
            col_order_meta['depth_sort'] = col_order_meta['Depth_Num'].fillna(999999)
            col_order_meta['nat_sort'] = col_order_meta['Col_Label'].apply(natural_sort_key)
            ordered_cols = col_order_meta.sort_values(by=['depth_sort', 'nat_sort'])['Col_Label'].tolist()

            if resample_hourly:
                tab_df['timestamp'] = tab_df['timestamp'].dt.floor('1h')

            wide_df = tab_df.pivot_table(
                index='timestamp',
                columns='Col_Label',
                values='temperature',
                aggfunc='mean' if resample_hourly else 'first'
            ).reindex(columns=ordered_cols).round(1).reset_index()
