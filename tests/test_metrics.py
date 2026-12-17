from qcom_prom_exporter.metrics import Store


def test_render_families_labels_and_values():
    s = Store()
    s.family("b_total", "counter", "A counter")
    s.family("a_ratio", "gauge", 'A gauge with "quotes"')
    s.add("b_total", 1.5, chip="ina232", sensor="power1")
    s.add("b_total", 1.5, chip="ina232", sensor="power1")
    s.set("a_ratio", 0.25)
    text = s.render()
    assert text.splitlines() == [
        '# HELP a_ratio A gauge with "quotes"',
        "# TYPE a_ratio gauge",
        "a_ratio 0.25",
        "# HELP b_total A counter",
        "# TYPE b_total counter",
        'b_total{chip="ina232",sensor="power1"} 3',
    ]


def test_empty_family_is_not_rendered_and_label_values_are_escaped():
    s = Store()
    s.family("empty", "gauge", "nothing yet")
    s.family("x", "gauge", "x")
    s.set("x", 1, name='a"b\\c')
    assert s.render() == '# HELP x x\n# TYPE x gauge\nx{name="a\\"b\\\\c"} 1\n'
