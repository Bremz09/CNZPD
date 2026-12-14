#!/usr/bin/env python
# coding: utf-8

"""Performance guidelines for timed track events.

For each World Championships, the guideline for an event is the slowest valid
time ridden by any podium finisher (rider or team) in any round of that
competition. The page then averages that value across the selected World
Championships (the last three by default).

The LA Olympics view uses the same yearly values, but fits a linear regression
through them (the last four World Championships by default) and projects it
forward one year to give the guideline.
"""

from __future__ import annotations

import pickle
import re
from datetime import time
from io import BytesIO

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import streamlit_authenticator as stauth

st.set_page_config(
    page_title="CNZ Performance Database",
    page_icon=":bike:",
    layout="wide",
)

WORKBOOKS = {
    "Men": "pages/MensRaceResults.xlsm",
    "Women": "pages/WomensRaceResults.xlsm",
}

# Timed events. "kind" sets how the podium is found:
#   finals  - podium comes from the F stage of the same sheet
#   qual200 - podium comes from "podium_sheet" (its final-rank column); times
#             are the podium riders' flying 200m qualifying times
# "entrant" is the column that identifies the same rider/team across rounds.
EVENTS = {
    "Men": [
        {"name": "Sprint", "sheet": "Sprint Qual", "kind": "qual200", "podium_sheet": "Sprint", "entrant": "Athlete"},
        {"name": "Keirin", "sheet": "Sprint Qual", "kind": "qual200", "podium_sheet": "Keirin", "entrant": "Athlete"},
        {"name": "Team Sprint", "sheet": "Team Sprint", "kind": "finals", "entrant": "Country"},
        {"name": "Team Pursuit", "sheet": "Team Pursuit", "kind": "finals", "entrant": "Country"},
        {"name": "Individual Pursuit", "sheet": "Individual Pursuit", "kind": "finals", "entrant": "Athlete"},
        {"name": "1km TT", "sheet": "1k TT", "kind": "finals", "entrant": "Athlete"},
    ],
    "Women": [
        {"name": "Sprint", "sheet": "Sprint Qual", "kind": "qual200", "podium_sheet": "Sprint", "entrant": "Athlete"},
        {"name": "Keirin", "sheet": "Sprint Qual", "kind": "qual200", "podium_sheet": "Keirin", "entrant": "Athlete"},
        {"name": "Team Sprint", "sheet": "Team Sprint", "kind": "finals", "entrant": "Country"},
        {"name": "Team Pursuit", "sheet": "Team Pursuit", "kind": "finals", "entrant": "Country"},
        {"name": "Individual Pursuit", "sheet": "Individual Pursuit", "kind": "finals", "entrant": "Athlete"},
        {"name": "1km TT", "sheet": "1k TT", "kind": "finals", "entrant": "Athlete"},
    ],
}

# Points-based events: the guideline is the average points total of the rider
# or team that finished third, across the selected World Championships.
# "stage" limits the rows to one stage (e.g. the Madison final, not its heats).
POINTS_EVENTS = [
    {"name": "Omnium", "sheet": "OM-Points", "points": "Final", "names": ["Name"], "stage": None},
    {"name": "Points Race", "sheet": "Points", "points": "Total", "names": ["Name"], "stage": None},
    {"name": "Madison", "sheet": "Madison", "points": "Total", "names": ["Rider1", "Rider2"], "stage": "F"},
]

TIME_COLUMN_CANDIDATES = ["Seconds", "Time", "200m"]

WORLD_CHAMPS_MODE = "World Champs Performance Guidelines"
OLYMPICS_MODE = "LA Olympics Guidelines"
DEFAULT_YEAR_COUNT = {WORLD_CHAMPS_MODE: 3, OLYMPICS_MODE: 4}
# World Championship events that are not on the Olympic programme, so they are
# left off the LA Olympics page.
NON_OLYMPIC_EVENTS = {"Individual Pursuit", "1km TT", "Points Race"}


def compute_guideline(values: dict[int, float], projection_year: int | None) -> dict:
    """Average the yearly values, or, with a projection year, fit a straight
    line through them and read off the value at that year."""
    result = {"guideline": None, "slope": None, "intercept": None, "note": None}
    if not values:
        return result
    years = np.array(list(values), dtype=float)
    data = np.array(list(values.values()), dtype=float)
    if projection_year is None:
        result["guideline"] = float(data.mean())
    elif len(values) < 2:
        result["guideline"] = float(data[0])
        result["note"] = "only one World Championships available, so no trend can be fitted; its value is used as-is"
    else:
        slope, intercept = np.polyfit(years, data, 1)
        result.update(
            guideline=float(slope * projection_year + intercept),
            slope=float(slope),
            intercept=float(intercept),
        )
    return result


def parse_time_to_seconds(value) -> float | None:
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if isinstance(value, (int, float)):
        numeric_value = float(value)
        # Values below 1 are Excel day fractions.
        return numeric_value * 86400.0 if numeric_value < 1 else numeric_value
    if isinstance(value, (pd.Timestamp, time)):
        return (
            value.hour * 3600
            + value.minute * 60
            + value.second
            + value.microsecond / 1_000_000
        )
    if isinstance(value, pd.Timedelta):
        return float(value.total_seconds())

    text = str(value).strip()
    if text == "":
        return None
    minute_second_match = re.fullmatch(r"(\d+):(\d{2}(?:\.\d+)?)", text)
    if minute_second_match:
        return int(minute_second_match.group(1)) * 60 + float(minute_second_match.group(2))
    delta = pd.to_timedelta(text, errors="coerce")
    if pd.notna(delta):
        return float(delta.total_seconds())
    as_num = pd.to_numeric(text, errors="coerce")
    if pd.notna(as_num):
        numeric_value = float(as_num)
        return numeric_value * 86400.0 if numeric_value < 1 else numeric_value
    return None


def format_time(seconds: float | None) -> str:
    if seconds is None or pd.isna(seconds):
        return "-"
    total = float(seconds)
    if total < 100:
        return f"{total:.3f}"
    minutes = int(total // 60)
    return f"{minutes}:{total - minutes * 60:06.3f}"


def normalise_entrant(value) -> str:
    return re.sub(r"\s+", " ", str(value)).strip().casefold()


def row_seconds(row: pd.Series) -> float | None:
    for column in TIME_COLUMN_CANDIDATES:
        if column in row.index:
            seconds = parse_time_to_seconds(row[column])
            if seconds is not None and seconds > 0:
                return seconds
    return None


@st.cache_data
def load_results(sex: str) -> dict[str, pd.DataFrame]:
    sheets = sorted(
        {event["sheet"] for event in EVENTS[sex]}
        | {event["sheet"] for event in POINTS_EVENTS}
        | {event["podium_sheet"] for event in EVENTS[sex] if "podium_sheet" in event}
    )
    frames = pd.read_excel(WORKBOOKS[sex], engine="openpyxl", sheet_name=sheets)
    cleaned = {}
    for sheet_name, df in frames.items():
        df = df.copy()
        df["Event"] = df["Event"].astype(str).str.strip()
        df = df[df["Event"] == "WCH"].copy()
        df["Year"] = pd.to_numeric(df["Year"], errors="coerce")
        df = df.dropna(subset=["Year"])
        df["Year"] = df["Year"].astype(int)
        for column in ("Stage", "Heat"):
            if column in df.columns:
                df[column] = df[column].astype(str).str.strip().replace({"nan": ""})
        df["Rank_num"] = pd.to_numeric(df["Rank"], errors="coerce")
        cleaned[sheet_name] = df
    return cleaned


def finals_podium(df_year: pd.DataFrame, entrant_col: str) -> dict[str, int]:
    """Map entrant -> final place (1-3) from a sheet's F stage.

    Heat G is the gold final (ranks 1/2). Heat B is the bronze final, which is
    recorded as 3/4 in some sheets and 1/2 in others, so the heat winner is
    taken as bronze. Finals without a heat (e.g. the 1km TT) use Rank directly.
    """
    finals = df_year[df_year["Stage"] == "F"]
    podium = {}
    for _, row in finals.iterrows():
        rank = row["Rank_num"]
        if pd.isna(rank):
            continue
        heat = str(row.get("Heat", "")).upper()
        if heat == "G":
            place = int(rank) if rank in (1, 2) else None
        elif heat == "B":
            place = 3 if rank in (1, 3) else None
        else:
            place = int(rank) if 1 <= rank <= 3 else None
        if place is not None:
            podium[normalise_entrant(row[entrant_col])] = place
    return podium


FINAL_RANK_COLUMNS = ["Final_Rank", "Final Rank", "FinalRank"]


def final_rank_podium(podium_year: pd.DataFrame) -> dict[str, int]:
    """Map athlete -> final place (1-3) from a sheet with an overall final-rank column."""
    rank_column = next(c for c in FINAL_RANK_COLUMNS if c in podium_year.columns)
    final_rank = pd.to_numeric(podium_year[rank_column], errors="coerce")
    medallists = podium_year[final_rank.between(1, 3)].assign(Place=final_rank)
    return {
        normalise_entrant(row["Athlete"]): int(row["Place"])
        for _, row in medallists.drop_duplicates("Athlete").iterrows()
    }


def podium_rides(results: dict[str, pd.DataFrame], event: dict, year: int) -> tuple[pd.DataFrame, list[str]]:
    """All rides at a World Championships by that year's podium finishers."""
    df = results[event["sheet"]]
    df_year = df[df["Year"] == year]
    entrant_col = event["entrant"]

    if event["kind"] == "qual200":
        podium_df = results[event["podium_sheet"]]
        podium_year = podium_df[podium_df["Year"] == year]
        podium = final_rank_podium(podium_year)
        podium_names = {normalise_entrant(name): name for name in podium_year["Athlete"]}
    else:
        podium = finals_podium(df_year, entrant_col)
        podium_names = {}

    keys = df_year[entrant_col].map(normalise_entrant)
    rides = df_year[keys.isin(podium)].copy()
    rides["Place"] = keys[keys.isin(podium)].map(podium)
    rides["Seconds"] = rides.apply(row_seconds, axis=1)

    display_names = podium_names | {normalise_entrant(name): name for name in df_year[entrant_col]}
    missing = [
        display_names.get(key, key)
        for key in podium
        if key not in set(rides.loc[rides["Seconds"].notna(), entrant_col].map(normalise_entrant))
    ]
    return rides, missing


def build_event_guideline(
    results: dict[str, pd.DataFrame], event: dict, years: list[int], projection_year: int | None = None
) -> dict:
    yearly = {}
    rides_by_year = {}
    notes = []
    for year in years:
        rides, missing = podium_rides(results, event, year)
        if missing:
            notes.append(f"{year}: no valid time for {', '.join(missing)}, so they are left out")
        valid = rides.dropna(subset=["Seconds"])
        if len(valid) == 0:
            continue
        slowest = valid.loc[valid["Seconds"].idxmax()]
        yearly[year] = slowest
        rides_by_year[year] = rides
        blank = rides["Seconds"].isna().sum()
        if blank:
            notes.append(f"{year}: {blank} podium ride(s) have no time (caught/DNF/not recorded) and are ignored")
    fit = compute_guideline({year: float(row["Seconds"]) for year, row in yearly.items()}, projection_year)
    if fit["note"]:
        notes.append(fit["note"])
    return {**fit, "yearly": yearly, "rides": rides_by_year, "notes": notes}


def build_points_guideline(
    results: dict[str, pd.DataFrame], event: dict, years: list[int], projection_year: int | None = None
) -> dict:
    df = results[event["sheet"]]
    if event["stage"]:
        df = df[df["Stage"] == event["stage"]]
    third = df[(df["Rank_num"] == 3) & df["Year"].isin(years)].copy()
    third["Points"] = pd.to_numeric(third[event["points"]], errors="coerce")
    third = third.dropna(subset=["Points"]).sort_values("Year")

    yearly = {}
    notes = []
    for year in years:
        year_rows = third[third["Year"] == year]
        if len(year_rows) == 0:
            continue
        if len(year_rows) > 1:
            notes.append(f"{year}: {len(year_rows)} third-place rows found; the first is used")
        yearly[year] = year_rows.iloc[0]
    fit = compute_guideline({year: float(row["Points"]) for year, row in yearly.items()}, projection_year)
    if fit["note"]:
        notes.append(fit["note"])
    return {**fit, "yearly": yearly, "notes": notes}


def describe_points_entrant(row: pd.Series, event: dict) -> str:
    riders = " / ".join(str(row[column]) for column in event["names"] if pd.notna(row.get(column)))
    country = row.get("Country", row.get("Nat", ""))
    return f"{riders} ({country})" if pd.notna(country) and country != "" else riders


def stage_label(row: pd.Series) -> str:
    stage = str(row.get("Stage", "") or "")
    heat = str(row.get("Heat", "") or "")
    if stage == "" and "100m" in row.index:
        return "Q"
    if stage == "F" and heat in ("G", "B"):
        return f"F ({'Gold' if heat == 'G' else 'Bronze'})"
    if stage and heat and heat != stage:
        return f"{stage} heat {heat}"
    return stage or "-"


def describe_ride(row: pd.Series, entrant_col: str) -> str:
    return f"{row[entrant_col]} ({stage_label(row)}, place {int(row['Place'])})"


def trend_figure(summary: dict, value_key: str, projection_year: int, is_time: bool) -> go.Figure:
    """Yearly values, the fitted trend line and the projected guideline."""
    years = list(summary["yearly"])
    values = [float(row[value_key]) for row in summary["yearly"].values()]
    label = format_time if is_time else (lambda v: f"{v:.1f} pts")

    figure = go.Figure()
    figure.add_trace(
        go.Scatter(
            x=years,
            y=values,
            mode="markers+lines",
            name="World Championships",
            line=dict(color="#1f77b4", width=1, dash="dot"),
            marker=dict(size=10, color="#1f77b4"),
            text=[label(v) for v in values],
            hovertemplate="%{x}: %{text}<extra></extra>",
        )
    )
    if summary["slope"] is not None:
        line_years = [min(years), projection_year]
        figure.add_trace(
            go.Scatter(
                x=line_years,
                y=[summary["slope"] * year + summary["intercept"] for year in line_years],
                mode="lines",
                name="Linear trend",
                line=dict(color="#7f7f7f", width=2, dash="dash"),
                hoverinfo="skip",
            )
        )
    figure.add_trace(
        go.Scatter(
            x=[projection_year],
            y=[summary["guideline"]],
            mode="markers+text",
            name=f"{projection_year} prediction",
            marker=dict(size=14, color="#d62728", symbol="star"),
            text=[label(summary["guideline"])],
            textposition="top center",
            hovertemplate=f"{projection_year} prediction: %{{text}}<extra></extra>",
        )
    )
    figure.update_layout(
        xaxis=dict(title="Year", tickmode="array", tickvals=years + [projection_year], tickformat="d"),
        yaxis=dict(title="Time (s)" if is_time else "Points"),
        height=420,
        margin=dict(l=40, r=20, t=30, b=40),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0),
    )
    return figure


def guideline_excel_data(table: pd.DataFrame, points_table: pd.DataFrame) -> bytes:
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        export = table.drop(columns=["Guideline"]).rename(columns={"Guideline (s)": "Guideline"})
        export.to_excel(writer, sheet_name="Timed Events", index=False)
        worksheet = writer.sheets["Timed Events"]
        time_columns = [
            index + 1
            for index, column in enumerate(export.columns)
            if column == "Guideline" or str(column).isdigit()
        ]
        for row_number in range(2, len(export) + 2):
            for column_number in time_columns:
                cell = worksheet.cell(row_number, column_number)
                if not isinstance(cell.value, (int, float)):
                    continue
                if cell.value >= 100:
                    # Pursuit times: store as an Excel time so they show as m:ss.000.
                    cell.value = cell.value / 86400
                    cell.number_format = "m:ss.000"
                else:
                    cell.number_format = "0.000"
        points_table.to_excel(writer, sheet_name="Points Events", index=False)
        for sheet in writer.sheets.values():
            # Write year headers as numbers, not text, and widen columns to fit.
            for header in sheet[1]:
                if isinstance(header.value, str) and header.value.isdigit():
                    header.value = int(header.value)
            for column_cells in sheet.columns:
                width = max(len(str(c.value)) if c.value is not None else 0 for c in column_cells)
                sheet.column_dimensions[column_cells[0].column_letter].width = min(max(width, 9) + 2, 40)
    return buffer.getvalue()


with open("hashed_pw.pkl", "rb") as file:
    hashed_passwords = pickle.load(file)

usernames = ["CNZ"]
names = ["CNZ"]

credentials = {"usernames": {}}
for uname, name, pwd in zip(usernames, names, hashed_passwords):
    credentials["usernames"].update({uname: {"name": name, "password": pwd}})

authenticator = stauth.Authenticate(credentials, "CNZPD_v2", "abcdef", cookie_expiry_days=30)
try:
    login_result = authenticator.login(location="main", fields={'Form name': 'Login', 'Username': 'Username', 'Password': 'Password', 'Login': 'Login'})
except TypeError:
    login_result = authenticator.login("Login", "main")

if isinstance(login_result, tuple) and len(login_result) == 3:
    name, authentication_status, username = login_result
    st.session_state["name"] = name
    st.session_state["authentication_status"] = authentication_status
    st.session_state["username"] = username
else:
    name = st.session_state.get("name")
    authentication_status = st.session_state.get("authentication_status")
    username = st.session_state.get("username")

if authentication_status is False:
    st.error("Username/password is incorrect")

if authentication_status is None:
    st.warning("Please enter your username and password")

if authentication_status:
    mode = st.selectbox("Guidelines:", [WORLD_CHAMPS_MODE, OLYMPICS_MODE])
    is_projection = mode == OLYMPICS_MODE
    st.title(mode)
    if is_projection:
        st.caption(
            "Timed events: for each World Championships, the value is the slowest "
            "time ridden by any podium finisher in any round (qualifying, first round or "
            "finals). A linear regression is fitted through those values across the "
            "selected World Championships and projected forward one year to give the "
            "guideline. Sprint and Keirin use the flying 200m qualifying times of the "
            "match-sprint and Keirin medallists respectively. "
            "Points events: the same projection is applied to the points total of the "
            "third-place finisher."
        )
    else:
        st.caption(
            "Timed events: for each World Championships, the guideline is the slowest "
            "time ridden by any podium finisher in any round (qualifying, first round or "
            "finals). The page averages that time across the selected World Championships. "
            "Sprint and Keirin use the flying 200m qualifying times of the match-sprint "
            "and Keirin medallists respectively. "
            "Points events: the guideline is the average points total of the third-place "
            "finisher across the selected World Championships."
        )

    results = {sex: load_results(sex) for sex in WORKBOOKS}

    all_years = sorted(
        {
            int(year)
            for sex, events in EVENTS.items()
            for event in events + POINTS_EVENTS
            for year in results[sex][event["sheet"]]["Year"].unique()
        }
    )
    year_count = st.number_input(
        "Number of most recent World Championships to "
        + ("fit the trend to:" if is_projection else "average:"),
        min_value=1,
        max_value=len(all_years),
        value=min(DEFAULT_YEAR_COUNT[mode], len(all_years)),
        step=1,
        # A separate key per mode so each view keeps its own default.
        key=f"year_count_{mode}",
    )
    latest_year = st.select_slider(
        "Latest World Championships to include:",
        options=all_years,
        value=all_years[-1],
    )
    projection_year = latest_year + 1 if is_projection else None
    if is_projection:
        st.caption(f"Guidelines are projected to {projection_year}.")

    def event_shown(event: dict) -> bool:
        return not is_projection or event["name"] not in NON_OLYMPIC_EVENTS

    def selected_event_years(sex: str, event: dict) -> list[int]:
        df = results[sex][event["sheet"]]
        if event.get("stage"):
            df = df[df["Stage"] == event["stage"]]
        years = set(df["Year"].unique())
        if "podium_sheet" in event:
            years &= set(results[sex][event["podium_sheet"]]["Year"].unique())
        return sorted(year for year in years if year <= latest_year)[-int(year_count):]

    rows = []
    details = {}
    for sex, events in EVENTS.items():
        for event in filter(event_shown, events):
            event_years = selected_event_years(sex, event)
            summary = build_event_guideline(results[sex], event, event_years, projection_year)
            details[(sex, event["name"])] = (event, summary)
            row = {
                "Sex": sex,
                "Event": event["name"],
                "Guideline": format_time(summary["guideline"]),
                "Guideline (s)": round(summary["guideline"], 3) if summary["guideline"] else None,
                "Years used": ", ".join(str(year) for year in summary["yearly"]) or "none",
            }
            for year, slowest in summary["yearly"].items():
                row[str(year)] = round(float(slowest["Seconds"]), 3)
            rows.append(row)

    table = pd.DataFrame(rows)
    year_columns = sorted(column for column in table.columns if str(column).isdigit())
    table = table[["Sex", "Event", "Guideline", "Guideline (s)", "Years used"] + year_columns]

    points_rows = []
    points_details = {}
    for sex in EVENTS:
        for event in filter(event_shown, POINTS_EVENTS):
            summary = build_points_guideline(
                results[sex], event, selected_event_years(sex, event), projection_year
            )
            points_details[(sex, event["name"])] = (event, summary)
            row = {
                "Sex": sex,
                "Event": event["name"],
                "Guideline (pts)": round(summary["guideline"], 1) if summary["guideline"] is not None else None,
                "Years used": ", ".join(str(year) for year in summary["yearly"]) or "none",
            }
            for year, third in summary["yearly"].items():
                row[str(year)] = int(third["Points"]) if float(third["Points"]).is_integer() else float(third["Points"])
            points_rows.append(row)

    points_table = pd.DataFrame(points_rows)
    points_year_columns = sorted(column for column in points_table.columns if str(column).isdigit())
    points_table = points_table[["Sex", "Event", "Guideline (pts)", "Years used"] + points_year_columns]

    short_events = [
        f"{row['Sex']} {row['Event']}"
        for summary_table in (table, points_table)
        for _, row in summary_table.iterrows()
        if len(row["Years used"].split(", ")) < int(year_count)
    ]
    if short_events:
        st.info(
            "Fewer World Championships than requested are available for: "
            + "; ".join(short_events)
            + (
                ". Their trend is fitted to the years shown."
                if is_projection
                else ". Their guideline is the average of the years shown."
            )
        )

    st.subheader("Timed Events")
    st.caption("Year columns show that World Championships' slowest podium time.")
    men_col, women_col = st.columns(2)
    for column, sex in ((men_col, "Men"), (women_col, "Women")):
        with column:
            st.markdown(f"#### {sex}")
            sex_table = table[table["Sex"] == sex].drop(columns=["Sex"])
            sex_table = sex_table.dropna(axis=1, how="all")
            for year_column in [c for c in sex_table.columns if str(c).isdigit()]:
                sex_table[year_column] = sex_table[year_column].map(
                    lambda value: format_time(value) if pd.notna(value) else ""
                )
            st.dataframe(
                sex_table.style.format({"Guideline (s)": "{:.3f}"}, na_rep=""),
                use_container_width=True,
                hide_index=True,
            )

    st.subheader("Points Events")
    st.caption("Year columns show the third-place points total at that World Championships.")
    men_col, women_col = st.columns(2)
    for column, sex in ((men_col, "Men"), (women_col, "Women")):
        with column:
            st.markdown(f"#### {sex}")
            sex_table = points_table[points_table["Sex"] == sex].drop(columns=["Sex"])
            sex_table = sex_table.dropna(axis=1, how="all")
            st.dataframe(
                sex_table.style.format(
                    {
                        c: ("{:.1f}" if c == "Guideline (pts)" else "{:g}")
                        for c in sex_table.columns
                        if c == "Guideline (pts)" or str(c).isdigit()
                    },
                    na_rep="",
                ),
                use_container_width=True,
                hide_index=True,
            )

    st.download_button(
        "Download guidelines as Excel",
        data=guideline_excel_data(table, points_table),
        file_name=(
            f"la_olympics_guidelines_{projection_year}.xlsx"
            if is_projection
            else "performance_guidelines.xlsx"
        ),
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    def guideline_help(summary: dict) -> str:
        count = len(summary["yearly"])
        if not is_projection:
            return f"Average of {count} World Championships"
        if summary["slope"] is None:
            return "Only one World Championships available, so no trend could be fitted"
        return f"Linear trend through {count} World Championships, projected to {projection_year}"

    st.subheader("Breakdown")
    filter_col1, filter_col2 = st.columns(2)
    with filter_col1:
        selected_sex = st.selectbox("Select Sex:", list(EVENTS))
    with filter_col2:
        selected_event = st.selectbox(
            "Select Event:",
            [event["name"] for event in EVENTS[selected_sex] if event_shown(event)]
            + [event["name"] for event in POINTS_EVENTS if event_shown(event)],
        )

    if (selected_sex, selected_event) in points_details:
        event, summary = points_details[(selected_sex, selected_event)]
        if not summary["yearly"]:
            st.warning("No third-place results found for this event in the selected World Championships.")
            st.stop()
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Year": year,
                        "Location": third.get("Location", ""),
                        "Third place": describe_points_entrant(third, event),
                        "Points": third["Points"],
                    }
                    for year, third in summary["yearly"].items()
                ]
            ).style.format({"Points": "{:g}"}),
            use_container_width=True,
            hide_index=True,
        )
        st.metric(
            f"{selected_sex} {selected_event} guideline"
            + (f" ({projection_year})" if is_projection else ""),
            f"{summary['guideline']:.1f} pts",
            help=guideline_help(summary),
        )
        if is_projection:
            st.plotly_chart(
                trend_figure(summary, "Points", projection_year, is_time=False),
                use_container_width=True,
            )
        for note in summary["notes"]:
            st.caption(f"Note: {note}")
        st.stop()

    event, summary = details[(selected_sex, selected_event)]
    entrant_col = event["entrant"]

    if not summary["yearly"]:
        st.warning("No podium times found for this event in the selected World Championships.")
        st.stop()

    breakdown = pd.DataFrame(
        [
            {
                "Year": year,
                "Location": slowest.get("Location", ""),
                "Slowest podium ride": describe_ride(slowest, entrant_col),
                "Time": format_time(slowest["Seconds"]),
            }
            for year, slowest in summary["yearly"].items()
        ]
    )
    st.dataframe(breakdown, use_container_width=True, hide_index=True)
    st.metric(
        f"{selected_sex} {selected_event} guideline"
        + (f" ({projection_year})" if is_projection else ""),
        format_time(summary["guideline"]),
        help=guideline_help(summary),
    )
    if is_projection:
        st.plotly_chart(
            trend_figure(summary, "Seconds", projection_year, is_time=True),
            use_container_width=True,
        )

    for note in summary["notes"]:
        st.caption(f"Note: {note}")

    with st.expander("Show all podium rides used"):
        for year, rides in summary["rides"].items():
            st.markdown(f"**{year}**")
            slowest_index = summary["yearly"][year].name
            view = pd.DataFrame(
                {
                    "Place": rides["Place"].astype(int),
                    entrant_col: rides[entrant_col],
                    "Round": rides.apply(stage_label, axis=1),
                    "Time": rides["Seconds"].map(format_time),
                    "Slowest": rides.index == slowest_index,
                },
                index=rides.index,
            ).sort_values(["Place", "Round"])
            st.dataframe(
                view.style.apply(
                    lambda row: [
                        "background-color: #f8cd56" if row["Slowest"] else "" for _ in row
                    ],
                    axis=1,
                ),
                use_container_width=True,
                hide_index=True,
            )
