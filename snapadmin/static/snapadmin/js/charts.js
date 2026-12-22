// snapadmin/static/snapadmin/js/charts.js
//
// Draws every <canvas data-snap-chart="<id of a json_script element>">, so a page needs no
// inline script (strict Content-Security-Policy). Accepted data:
//   {"type": "bar"|"line", "labels": [...], "datasets": [{"label": "...", "data": [...]}]}
// or {"labels": [...], "counts": [...]}, the series named by the canvas's data-snap-label.
// Colours are chosen here, never taken from the data. Without window.Chart it does nothing.

(function () {
    "use strict";

    var PALETTE = ["#3b82f6", "#8b5cf6", "#10b981", "#f59e0b", "#ef4444", "#0891b2"];

    function draw(canvas) {
        var source = document.getElementById(canvas.getAttribute("data-snap-chart"));
        if (!source) return;
        var data = JSON.parse(source.textContent);
        var type = data.type === "line" ? "line" : "bar";
        var series = data.datasets ||
            [{ label: canvas.getAttribute("data-snap-label") || "", data: data.counts }];

        new window.Chart(canvas.getContext("2d"), {
            type: type,
            data: {
                labels: data.labels,
                datasets: series.map(function (entry, index) {
                    var colour = PALETTE[index % PALETTE.length];
                    return {
                        label: entry.label,
                        data: entry.data,
                        backgroundColor: colour,
                        borderColor: colour,
                        borderRadius: 8
                    };
                })
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    y: { beginAtZero: true, grid: { display: false } },
                    x: { grid: { display: false } }
                },
                plugins: { legend: { display: series.length > 1 } }
            }
        });
    }

    function drawAll() {
        if (!window.Chart) return;
        document.querySelectorAll("canvas[data-snap-chart]").forEach(draw);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", drawAll);
    } else {
        drawAll();
    }
})();
