"""Chart window for a query result (issue #354).

A non-modal window holding a snapshot of the result DataFrame, drawn with
QtCharts. Column roles and sampling live in services/chart_model.py; this
file is only controls + drawing.
"""
from PySide6.QtCharts import (
    QAreaSeries,
    QBarCategoryAxis,
    QBarSeries,
    QBarSet,
    QChart,
    QChartView,
    QLineSeries,
    QPieSeries,
    QScatterSeries,
    QValueAxis,
)
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QPainter, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from services import chart_model

_KIND_LABELS = {"bar": "Bar", "line": "Line", "area": "Area", "pie": "Pie", "scatter": "Scatter"}


def _app_is_dark() -> bool:
    return QApplication.palette().window().color().lightness() < 128


class ChartDialog(QDialog):
    def __init__(self, df, spec: chart_model.ChartSpec | None = None, title: str = "Chart", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(900, 600)
        # Snapshot: re-running the query in the tab mustn't mutate the chart underneath.
        self._df = df.copy()
        spec = spec or chart_model.infer_spec(self._df)
        self._numeric = chart_model.numeric_columns(self._df)

        layout = QVBoxLayout(self)
        controls = QHBoxLayout()

        self.kind_combo = QComboBox()
        for k in chart_model.KINDS:
            self.kind_combo.addItem(_KIND_LABELS[k], k)
        self.kind_combo.setCurrentIndex(chart_model.KINDS.index(spec.kind))
        controls.addWidget(QLabel("Type"))
        controls.addWidget(self.kind_combo)

        self.x_combo = QComboBox()
        self.x_combo.addItems([str(c) for c in self._df.columns])
        if spec.x is not None:
            self.x_combo.setCurrentText(spec.x)
        controls.addWidget(QLabel("X"))
        controls.addWidget(self.x_combo)
        controls.addStretch()

        copy_btn = QPushButton("Copy chart comment")
        copy_btn.setToolTip("Copies a -- chart: comment; put it in the query to reopen this chart next time")
        copy_btn.clicked.connect(self._copy_directive)
        controls.addWidget(copy_btn)
        png_btn = QPushButton("Export PNG…")
        png_btn.clicked.connect(self._export_png)
        controls.addWidget(png_btn)
        layout.addLayout(controls)

        body = QHBoxLayout()
        self.y_list = QListWidget()
        self.y_list.setMaximumWidth(200)
        self.y_list.setToolTip("Y series (numeric columns)")
        for col in self._numeric:
            item = QListWidgetItem(col)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if col in spec.ys else Qt.Unchecked)
            self.y_list.addItem(item)
        body.addWidget(self.y_list)

        self.chart_view = QChartView()
        self.chart_view.setRenderHint(QPainter.Antialiasing)
        body.addWidget(self.chart_view, 1)
        layout.addLayout(body, 1)

        self.note_label = QLabel("")
        self.note_label.setStyleSheet("color: #8e8e93; font-size: 11px;")
        layout.addWidget(self.note_label)

        self.kind_combo.currentIndexChanged.connect(self._redraw)
        self.x_combo.currentIndexChanged.connect(self._redraw)
        self.y_list.itemChanged.connect(self._redraw)
        self._redraw()

    # ── spec from controls ───────────────────────────────────────
    def current_spec(self) -> chart_model.ChartSpec:
        ys = [
            self.y_list.item(i).text()
            for i in range(self.y_list.count())
            if self.y_list.item(i).checkState() == Qt.Checked
        ]
        return chart_model.ChartSpec(
            kind=self.kind_combo.currentData(), x=self.x_combo.currentText() or None, ys=ys,
        )

    # ── drawing ──────────────────────────────────────────────────
    def _redraw(self, *_):
        spec = self.current_spec()
        chart = QChart()
        chart.setTheme(QChart.ChartThemeDark if _app_is_dark() else QChart.ChartThemeLight)
        chart.legend().setVisible(True)
        chart.legend().setAlignment(Qt.AlignBottom)

        if not self._numeric:
            self.note_label.setText("No numeric columns in this result to chart.")
        elif not spec.ys:
            self.note_label.setText("Tick at least one Y column.")
        else:
            labels, series, sampled = chart_model.prepare(self._df, spec)
            note = f"{len(labels):,} points"
            if sampled:
                note = f"Showing {len(labels):,} evenly sampled rows of {len(self._df):,}"
            self.note_label.setText(note)
            if spec.kind == "pie":
                self._draw_pie(chart, labels, series[spec.ys[0]])
                if len(spec.ys) > 1:
                    self.note_label.setText(note + " · pie uses the first Y column only")
            elif spec.kind == "bar":
                self._draw_bar(chart, labels, series)
            else:
                self._draw_xy(chart, spec.kind, labels, series)

        old = self.chart_view.chart()
        self.chart_view.setChart(chart)
        if old is not None:
            old.deleteLater()

    @staticmethod
    def _draw_pie(chart, labels, values):
        pie = QPieSeries()
        for label, v in zip(labels, values):
            if v is not None and v > 0:
                pie.append(label, v)
        chart.addSeries(pie)

    @staticmethod
    def _draw_bar(chart, labels, series):
        bars = QBarSeries()
        for name, values in series.items():
            s = QBarSet(name)
            s.append([0.0 if v is None else v for v in values])
            bars.append(s)
        chart.addSeries(bars)
        x_axis = QBarCategoryAxis()
        x_axis.append(labels)
        chart.addAxis(x_axis, Qt.AlignBottom)
        bars.attachAxis(x_axis)
        y_axis = QValueAxis()
        chart.addAxis(y_axis, Qt.AlignLeft)
        bars.attachAxis(y_axis)

    @staticmethod
    def _draw_xy(chart, kind, labels, series):
        # X is the row position. Small results get a category axis with the
        # real X labels (QtCharts maps point x=i onto category i); larger
        # ones fall back to a numeric row axis, since hundreds of labels
        # would be unreadable anyway.
        if len(labels) <= 30:
            x_axis = QBarCategoryAxis()
            x_axis.append(labels)
            if len(labels) > 10:
                x_axis.setLabelsAngle(-45)
        else:
            x_axis = QValueAxis()
            x_axis.setLabelFormat("%d")
            x_axis.setRange(0, max(1, len(labels) - 1))
        y_axis = QValueAxis()
        chart.addAxis(x_axis, Qt.AlignBottom)
        chart.addAxis(y_axis, Qt.AlignLeft)
        lo, hi = None, None
        for name, values in series.items():
            pts = [QPointF(i, v) for i, v in enumerate(values) if v is not None]
            for p in pts:
                lo = p.y() if lo is None else min(lo, p.y())
                hi = p.y() if hi is None else max(hi, p.y())
            if kind == "scatter":
                s = QScatterSeries()
                s.setMarkerSize(7)
                s.append(pts)
            else:
                s = QLineSeries()
                s.append(pts)
                if kind == "area":
                    upper = s
                    s = QAreaSeries(upper)
                    s.setOpacity(0.6)
                    s._upper = upper  # keep the Python wrapper alive
            s.setName(name)
            chart.addSeries(s)
            s.attachAxis(x_axis)
            s.attachAxis(y_axis)
        if lo is not None:
            if kind == "area":
                lo = min(lo, 0.0)
            pad = (hi - lo) * 0.05 or 1.0
            y_axis.setRange(lo if kind == "area" and lo == 0 else lo - pad, hi + pad)

    # ── actions ──────────────────────────────────────────────────
    def _copy_directive(self):
        QGuiApplication.clipboard().setText(chart_model.directive_for(self.current_spec()))
        self.note_label.setText("Copied — paste it into the query, then reopen the chart.")

    def _export_png(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export chart", "chart.png", "PNG image (*.png)")
        if not path:
            return
        if not path.lower().endswith(".png"):
            path += ".png"
        if self.chart_view.grab().save(path, "PNG"):
            self.note_label.setText(f"Saved {path}")
        else:
            self.note_label.setText("Couldn't save the image.")
