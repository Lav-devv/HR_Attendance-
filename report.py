def generate_shareable_report(daily_df, selected_date):
    report_text = f"*Attendance Report: {selected_date}*\n\n"
    for _, row in daily_df.iterrows():
        has_media = bool(row.get("Has_Media", False))
        media_flag = "📸 Verified" if has_media else "⚠️ Missing Selfie/Geotag"
        time_val = row.get("Time", "—")
        status_val = row.get("Status", "Pending review")
        emp_val = row.get("Employee", "Unknown")
        report_text += f"- {emp_val}: {status_val} at {time_val} [{media_flag}]\n"
    return report_text


def generate_monthly_shareable_report(monthly_df, selected_month):
    report_text = f"*Monthly Attendance Summary ({selected_month})*\n"
    working_days = monthly_df["Total Working Days"].iloc[0] if not monthly_df.empty else 0
    report_text += f"_Total Working Days: {working_days}_\n\n"

    for _, row in monthly_df.iterrows():
        pct = float(row.get("Attendance %", 0.0))
        badge = "🟢" if pct >= 85 else ("🟡" if pct >= 75 else "🔴")
        report_text += (
            f"{badge} *{row['Employee']}*: *{pct}%* "
            f"(Present: {row['Present']}, Late: {row['Late']}, Absent: {row['Absent']})\n"
        )
    return report_text
