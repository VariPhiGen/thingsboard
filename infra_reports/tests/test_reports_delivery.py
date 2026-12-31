import smtplib
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from infra_reports import delivery, healthcheck, pipeline, state
from infra_reports.charts import nice_ticks, svg_line_chart, tick_labels
from infra_reports.collect import DeviceSummary, classify
from infra_reports.config import DEFAULT_PROFILES, REPORT_TZ, ConfigError, Settings
from infra_reports.delivery import ReportError, render_pdf, send_email
from infra_reports.layout import fmt_latest, fmt_val, is_fresh
from infra_reports.metrics import BUCKET_MS
from infra_reports.reports import REPORTS, generate_dg_set_html, generate_lt_panels_html, generate_ro_plant_html

START = 1_000 * BUCKET_MS
END = START + 48 * BUCKET_MS


def device(name, category, telemetry=None, ts=START + 10, **extra):
    telemetry = telemetry or {}
    base = {
        "id": name, "name": name, "type": DEFAULT_PROFILES[category][0], "category": category,
        "is_active": True, "last_activity": "2026-10-12 23:59:58",
        "telemetry": telemetry, "telemetry_ts": {k: ts for k in telemetry},
        "agg_24h": {}, "energy_24h_kwh": None, "energy_coverage": None,
        "alarms_count": 0, "alarm_types": {}, "active_alarms": [],
        "series_start_ts": START, "series_end_ts": END, "historical": True, "series_24h": {},
    }
    base.update(extra)
    return base


def settings(**overrides):
    values = dict(
        tb_urls=[], tb_tenant_user="", tb_tenant_pass="", tb_sysadmin_user="", tb_sysadmin_pass="", tb_tenant_id="",
        pdf_urls=["http://pdf"], smtp_host="smtp.x", smtp_port=465, smtp_user="u@x.com", smtp_pass="p",
        smtp_from="u@x.com", smtp_from_name="Ops", recipients=["a@x.com"], telegram_bot_token="", telegram_chat_ids=[],
        profiles=DEFAULT_PROFILES,
    )
    values.update(overrides)
    return Settings(**values)


class LayoutTest(unittest.TestCase):
    def test_fmt_val(self):
        self.assertIn("1,234.6 kW", fmt_val("1234.56", "kW"))
        self.assertIn("N/A", fmt_val("N/A", "kW"))
        self.assertNotIn("kW", fmt_val("N/A", "kW"))
        self.assertIn("Sensor Offline", fmt_val("32767", "°C"))
        self.assertIn("Sensor Error", fmt_val("error", "%"))
        self.assertIn("&lt;script&gt;", fmt_val("<script>"))

    def test_staleness(self):
        fresh = device("D", "dg", {"power_kw": "5"})
        stale = device("D", "dg", {"power_kw": "5"}, ts=START - 1)
        self.assertTrue(is_fresh(fresh, "power_kw"))
        self.assertFalse(is_fresh(stale, "power_kw"))
        self.assertIn("as of", fmt_latest(stale, "power_kw", "kW"))
        self.assertNotIn("as of", fmt_latest(fresh, "power_kw", "kW"))

    def test_classify_by_profile_not_name(self):
        self.assertEqual(classify({"name": "Anything", "type": "woodward_kg1500"}, DEFAULT_PROFILES), "dg")
        self.assertIsNone(classify({"name": "DG Set 9", "type": "default"}, DEFAULT_PROFILES))


class ChartsTest(unittest.TestCase):
    def test_nice_ticks_cover_range(self):
        ticks = nice_ticks(81.7, 100.0)
        self.assertLessEqual(ticks[0], 81.7)
        self.assertGreaterEqual(ticks[-1], 100.0)
        self.assertEqual(nice_ticks(0, 0)[0] < 0 < nice_ticks(0, 0)[-1], True)

    def test_small_range_ticks_have_distinct_labels(self):
        for hi in (0.06, 0.1, 0.0627, 0.3, 0.07):
            labels = tick_labels(nice_ticks(0, hi))
            self.assertEqual(len(labels), len(set(labels)), (hi, labels))
        self.assertEqual(tick_labels(nice_ticks(0, 0.1)), ["0", "0.025", "0.05", "0.075", "0.1"])
        self.assertEqual(tick_labels([0, 5, 10, 15]), ["0", "5", "10", "15"])
        self.assertEqual(tick_labels([0, 0.5, 1, 1.5]), ["0", "0.5", "1", "1.5"])
        self.assertEqual(tick_labels([0, 250, 500, 1000]), ["0", "250", "500", "1,000"])

    def test_constant_reading_with_float_noise(self):
        # Bucket averages of a constant reading differ only by float rounding (real LT / DG values)
        for lo, hi in ((431.3539999999958, 431.3539999999989), (26.699999999999918, 26.699999999999992)):
            ticks = nice_ticks(lo, hi)
            self.assertLess(ticks[0], lo)
            self.assertGreater(ticks[-1], hi)
            self.assertIn("<path", svg_line_chart([("a", "#000", [lo, hi, lo])], START))

    def test_empty_chart(self):
        self.assertIn("No valid readings", svg_line_chart([("a", "#000", [None, None])], START))
        self.assertIn("<path", svg_line_chart([("a", "#000", [1.0, 2.0, None, 3.0])], START))


class ReportsTest(unittest.TestCase):
    def summary(self, devices):
        return DeviceSummary(devices, START, END, historical=True)

    def test_all_reports_render_with_and_without_devices(self):
        full = self.summary([
            device("DG <1>", "dg", {"power_kw": "10", "dg_status": "RUNNING"}, energy_24h_kwh=100.0, energy_coverage=0.95,
                   agg_24h={"energy_kwh_24h_delta": 1000.0}, alarms_count=3, alarm_types={"DG Offline": 3}),
            device("LT", "lt", {"Transformer_1_voltage": "433", "Transformer_1_power": "500"}),
            device("Fire", "fire", {"cylinder_pressure_1": "true", "relay_online": "true"}),
            device("RO", "ro", {"tds": "123", "ph": "7.4"}),
        ])
        for _, _, _, render in REPORTS:
            for summary in (full, self.summary([])):
                html = render(summary)
                self.assertIn("</html>", html)
                self.assertNotIn("📊", html)

    def test_fire_report_has_no_trend_graph(self):
        html = REPORTS[2][3](self.summary([device("Fire", "fire", {"cylinder_pressure_1": "true"})]))
        self.assertNotIn("Time Series Trends", html)
        self.assertNotIn("<svg", html)

    def test_fire_ups_room2_report(self):
        ups_dev = device("Fire Suppression UPS Room 2", "fire", {f"fire_suppression_{i}_pressure": "1" if i > 6 else "0" for i in range(1, 11)})
        html = REPORTS[4][3](self.summary([ups_dev]))
        self.assertIn("UPS Room 2", html)
        self.assertIn("4 / 10 OK", html)
        self.assertIn("Fire Suppression 10", html)

    def test_dg_energy_and_meter_mismatch(self):
        html = generate_dg_set_html(self.summary([
            device("DG1", "dg", {}, energy_24h_kwh=100.0, energy_coverage=0.95, agg_24h={"energy_kwh_24h_delta": 1000.0}),
        ]))
        self.assertIn("100.0 kWh", html)          # KPI uses integrated power, not the meter
        self.assertIn("10.0x of power", html)     # meter disagreement is flagged
        self.assertIn("DG1", html)

    def test_names_are_escaped(self):
        html = generate_dg_set_html(self.summary([device("<b>x</b>", "dg")]))
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", html)

    def test_stale_lt_values_not_counted_as_live(self):
        html = generate_lt_panels_html(self.summary([
            device("LT", "lt", {"Transformer_1_voltage": "433", "Transformer_1_power": "678"}, ts=START - 1),
        ]))
        self.assertIn("NO LIVE DATA", html)
        self.assertIn("0.0 kW", html)  # total power excludes the stale 678 kW

    def test_ro_report_dashboard_alignment(self):
        # Verify all 7 dashboard telemetry keys are rendered and fresh data shows correctly
        ro = device("RO", "ro", {
            "tds_ppm": "55.0",
            "water_flow": "12.5",
            "salinity_ppm": "54.0",
            "ec_us_cm": "110.5",
            "temperature_c": "30.5",
            "pressure": "45.0",
            "ph": "7.2",
        }, agg_24h={
            "tds_ppm_24h_avg": 55.0, "tds_ppm_24h_min": 50.0, "tds_ppm_24h_max": 62.0,
            "water_flow_24h_avg": 12.0, "water_flow_24h_min": 0.0, "water_flow_24h_max": 15.0,
            "salinity_ppm_24h_avg": 54.0, "salinity_ppm_24h_min": 50.0, "salinity_ppm_24h_max": 60.0,
            "ec_us_cm_24h_avg": 110.0, "ec_us_cm_24h_min": 100.0, "ec_us_cm_24h_max": 120.0,
            "temperature_c_24h_avg": 30.0, "temperature_c_24h_min": 28.0, "temperature_c_24h_max": 32.0,
            "pressure_24h_avg": 45.0, "pressure_24h_min": 40.0, "pressure_24h_max": 50.0,
            "ph_24h_avg": 7.2, "ph_24h_min": 7.0, "ph_24h_max": 7.4,
        }, series_24h={
            "tds_ppm": [55.0] * 48,
            "water_flow": [12.0] * 48,
            "salinity_ppm": [54.0] * 48,
            "ec_us_cm": [110.0] * 48,
            "temperature_c": [30.0] * 48,
        })
        html = generate_ro_plant_html(self.summary([ro]))
        self.assertIn("TDS (Total Dissolved Solids)", html)
        self.assertIn("55 ppm", html)
        self.assertIn("Permeate Water Flow Rate", html)
        self.assertIn("12.5 L/min", html)
        self.assertIn("Salinity Level", html)
        self.assertIn("54 ppm", html)
        self.assertIn("Electrical Conductivity (EC)", html)
        self.assertIn("110.5 µS/cm", html)
        self.assertIn("Water Temperature", html)
        self.assertIn("30.5 °C", html)
        self.assertIn("RO Membrane Pressure", html)
        self.assertIn("45.0 psi", html)
        self.assertIn("pH Level", html)
        self.assertIn("7.2", html)
        self.assertIn("OPERATIONAL", html)
        self.assertNotIn("NO DATA IN PERIOD", html)

    def test_ro_report_stale_data_shows_no_data_in_period(self):
        ro_stale = device("RO", "ro", {"tds": "123"}, ts=START - 100, series_24h={})
        html = generate_ro_plant_html(self.summary([ro_stale]))
        self.assertIn("NO DATA IN PERIOD", html)



class DeliveryTest(unittest.TestCase):
    reports = [{"name": "R", "filename": "r.pdf", "pdf_bytes": b"%PDF-1.4"}]

    def test_refuses_to_send_with_missing_pdf(self):
        with mock.patch.object(smtplib, "SMTP_SSL") as smtp:
            with self.assertRaises(ReportError):
                send_email(settings(), [{"name": "R", "filename": "r.pdf", "pdf_bytes": None}], ["a@x.com"])
            smtp.assert_not_called()

    def test_requires_recipients(self):
        with self.assertRaises(ConfigError):
            send_email(settings(), self.reports, [])

    def setUp(self):
        patcher = mock.patch.object(delivery, "record_success")
        self.record_success = patcher.start()
        self.addCleanup(patcher.stop)

    def test_sends_once_with_all_attachments(self):
        day = datetime(2026, 10, 12, tzinfo=REPORT_TZ)
        reports = [dict(self.reports[0], report_day=day)]
        with mock.patch.object(smtplib, "SMTP_SSL") as smtp:
            server = smtp.return_value.__enter__.return_value = smtp.return_value
            server.send_message.return_value = {"b@x.com": (550, b"no")}
            self.assertTrue(send_email(settings(), reports, ["a@x.com", "b@x.com"]))
            msg = server.send_message.call_args.args[0]
            self.assertEqual([p.get_filename() for p in msg.iter_attachments()], ["r.pdf"])
            self.assertIn("12 Oct 2026", msg["Subject"])  # subject carries the report day, not today
        self.record_success.assert_called_once_with(day, ["a@x.com"], ["r.pdf"])

    def test_auth_failure_is_not_retried(self):
        with mock.patch.object(smtplib, "SMTP_SSL") as smtp, mock.patch.object(delivery.time, "sleep"):
            smtp.return_value.__enter__.return_value = smtp.return_value
            smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"bad")
            with self.assertRaises(ReportError):
                send_email(settings(), self.reports, ["a@x.com"])
            self.assertEqual(smtp.call_count, 1)

    def test_render_pdf_validates_content(self):
        session = mock.Mock()
        session.post.return_value = mock.Mock(status_code=200, content=b"<html>error</html>", text="")
        with self.assertRaises(ReportError):
            render_pdf(session, "http://pdf", "<html/>", "x.pdf")

    def test_build_reports_fails_closed(self):
        summary = DeviceSummary([], START, END, historical=True)
        with mock.patch.object(pipeline, "resolve_pdf_service", return_value="http://pdf"), \
                mock.patch.object(pipeline, "render_pdf", side_effect=[b"%PDF", ReportError("boom")]):
            with self.assertRaises(ReportError):
                pipeline.build_reports(summary, settings(), session=mock.Mock())

    def test_alert_without_telegram_config_does_not_raise(self):
        delivery.send_failure_alert(settings(), "stage", RuntimeError("x"))
        delivery.send_failure_alert(None, "stage", RuntimeError("x"))


class CollectTest(unittest.TestCase):
    def test_propagated_alarms_are_not_counted(self):
        from infra_reports.collect import collect_device
        client = mock.Mock()
        client.timeseries_keys.return_value = []
        client.latest.return_value = {}
        client.history.return_value = {}
        client.alarms.return_value = [
            {"type": "Low Fuel Level", "originator": {"id": "dg1"}},
            {"type": "Engine Overspeed", "originator": {"id": "dg2"}},  # propagated from another DG
        ]
        dev = collect_device(client, {"id": {"id": "dg1"}, "name": "DG1", "type": "woodward_kg1500"},
                             "dg", START, END, historical=True)
        self.assertEqual(dev["alarms_count"], 1)
        self.assertEqual(dev["alarm_types"], {"Low Fuel Level": 1})

    def test_screen_alarms(self):
        from infra_reports.collect import screen_alarms
        minute = 60_000
        alarms = [
            {"type": "DG Offline", "severity": "MAJOR", "startTs": 0, "clearTs": 5 * minute},          # kept
            {"type": "DG Offline", "severity": "MAJOR", "startTs": 0, "clearTs": 5 * minute},          # duplicate
            {"type": "DG Offline", "severity": "MAJOR", "startTs": 10 * minute, "clearTs": 11 * minute},  # flicker
            {"type": "DG Offline", "severity": "MAJOR", "startTs": 20 * minute, "clearTs": 0},         # still active
            {"type": "Engine Overspeed", "severity": "CRITICAL", "startTs": 30 * minute,
             "details": {"data": "Engine Overspeed detected: 32767 RPM (Threshold: > 1800 RPM)"}},  # sensor code
            {"type": "Engine Overspeed", "severity": "CRITICAL", "startTs": 40 * minute,
             "clearTs": 40 * minute + 1000, "details": {"data": "Engine Overspeed detected: 1932767.5 RPM"}},  # short critical
        ]
        kept, excluded = screen_alarms(alarms)
        self.assertEqual([a["startTs"] for a in kept], [0, 20 * minute, 40 * minute])
        self.assertEqual(excluded, {"duplicate": 1, "cleared within 2 min": 1, "sensor offline reading": 1})

    def test_excluded_alarms_shown_but_not_counted(self):
        dg = device("DG1", "dg", alarms_count=0, alarm_types={}, runs_24h=2, agg_24h={"run_hours_24h_delta": 0.7},
                    alarms_excluded={"cleared within 2 min": 861, "sensor offline reading": 7})
        html = generate_dg_set_html(DeviceSummary([dg], START, END, True))
        self.assertIn("No equipment alarms.", html)
        self.assertIn("Excludes data-quality events", html)
        self.assertIn("Note: 868 automatic notifications during the day came from monitoring data issues", html)
        self.assertNotIn("cleared within 2 min", html)   # internal reasons are not shown to the client
        self.assertIn("Ran 2× · 0.7 h", html)

    def test_dg_stops_and_stopped_engine_alarms_are_not_equipment_alarms(self):
        from infra_reports.collect import collect_device
        minute = 60_000
        client = mock.Mock()
        client.timeseries_keys.return_value = ["power_kw", "engine_rpm"]
        client.latest.return_value = {}
        client.history.return_value = {
            "power_kw": [{"ts": START + i * minute, "value": v} for i, v in enumerate([0, 500, 500, 0, 0, 450, 0])],
            "engine_rpm": [{"ts": START + i * minute, "value": v} for i, v in enumerate([0, 1500, 1500, 0, 0, 1500, 0])],
        }
        client.alarms.return_value = [
            {"type": "DG Offline", "severity": "MAJOR", "startTs": START + 3 * minute, "originator": {"id": "dg1"}},
            {"type": "Low Oil Pressure", "severity": "CRITICAL", "startTs": START + 4 * minute,
             "originator": {"id": "dg1"}},  # engine stopped: oil pressure is 0 by nature
            {"type": "Low Oil Pressure", "severity": "CRITICAL", "startTs": START + 2 * minute + 1,
             "originator": {"id": "dg1"}},  # engine running: a real fault
        ]
        dev = collect_device(client, {"id": {"id": "dg1"}, "name": "DG1", "type": "woodward_kg1500"},
                             "dg", START, END, historical=True)
        self.assertEqual(dev["runs_24h"], 2)
        self.assertEqual(dev["alarm_types"], {"Low Oil Pressure": 1})
        self.assertEqual(dev["operational_events"], {"DG Offline": 1})
        self.assertEqual(dev["alarms_excluded"], {"raised while engine stopped": 1})


class HealthCheckTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "last_success.json"
        self.now = datetime(2026, 10, 15, 9, 0, tzinfo=REPORT_TZ)

    def test_record_roundtrip_and_check(self):
        cfg = settings(recipients=["a@x.com", "b@x.com"])
        self.assertIn("no successful", healthcheck.check(cfg, self.now, self.path))
        state.record_success(datetime(2026, 10, 13, tzinfo=REPORT_TZ), ["a@x.com", "b@x.com"], ["r.pdf"], self.path)
        self.assertIn("2026-10-14 was not emailed", healthcheck.check(cfg, self.now, self.path))
        state.record_success(datetime(2026, 10, 14, tzinfo=REPORT_TZ), ["a@x.com"], ["r.pdf"], self.path)
        self.assertIn("not to: b@x.com", healthcheck.check(cfg, self.now, self.path))
        state.record_success(datetime(2026, 10, 14, tzinfo=REPORT_TZ), ["b@x.com", "a@x.com"], ["r.pdf"], self.path)
        self.assertIsNone(healthcheck.check(cfg, self.now, self.path))


class CliTest(unittest.TestCase):
    def test_no_action_is_an_error(self):
        import generate_separate_pdfs_report as cli
        with self.assertRaises(SystemExit) as ctx, mock.patch("sys.stderr"):
            cli.main([])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
