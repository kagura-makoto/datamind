import copy
import csv
import io
import json
import zipfile

import openpyxl
import pytest

from backend.data import (
    MAX_COLUMNS, MAX_ROWS, execute_operation, export_report, export_table,
    infer_operation, parse_file, profile_table, sample_table,
)


@pytest.fixture
def dirty():
    return {"columns": ["区域", "金额", "备注"], "rows": [
        ["华东", 10, "首单"], ["华东", None, ""], ["华南", 30, "正常"],
        ["华南", 30, "正常"], ["华东", "  ", "空白"], [None, 0, "零值"],
    ]}


def workbook_bytes(sheets):
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets.items():
        sheet = workbook.create_sheet(name)
        for row in rows:
            sheet.append(row)
    stream = io.BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def test_sample_uses_real_values_and_every_row_contributes():
    table = sample_table()
    assert len(table["rows"]) == 12
    assert table["columns"] == ["订单编号", "日期", "区域", "产品", "销售额"]
    assert sum(row[4] for row in table["rows"]) == 128400
    result = execute_operation(table, {"type": "group", "groupBy": "区域", "column": "销售额", "aggregate": "sum"})
    assert dict(result["table"]["rows"]) == {"华东": 42600, "华南": 34800, "华北": 29600, "西部": 21400}
    assert result["chart"]["values"] == [42600, 34800, 29600, 21400]


def test_profile_distinguishes_missing_zero_and_duplicates(dirty):
    profile = profile_table(dirty)
    assert profile["rowCount"] == 6
    assert profile["missingCells"] == 4
    assert profile["duplicateRows"] == 1
    amount = profile["fields"][1]
    assert amount["missing"] == 2
    assert amount["type"] == "number"
    assert amount["mean"] == 17.5
    assert amount["min"] == 0


def test_describe_ignores_missing_values(dirty):
    row = execute_operation(dirty, {"type": "describe", "column": "金额"})["table"]["rows"][0]
    assert row[:8] == ["金额", 4, 2, 0, 30, 70, 17.5, 20]
    assert row[8] == pytest.approx(15)


def test_group_means_and_empty_groups_are_not_zero():
    table = {"columns": ["组", "值"], "rows": [["A", 10], ["A", None], ["A", 20], ["B", None]]}
    mean = execute_operation(table, {"type": "group", "groupBy": "组", "column": "值", "aggregate": "mean"})
    assert mean["table"]["rows"] == [["A", 15], ["B", None]]
    assert mean["chart"]["values"] == [15]
    count = execute_operation(table, {"type": "group", "groupBy": "组", "column": "值", "aggregate": "count"})
    assert count["table"]["rows"] == [["A", 2], ["B", 0]]
    count_all = execute_operation(table, {"type": "group", "groupBy": "组", "aggregate": "count"})
    assert count_all["table"]["rows"] == [["A", 3], ["B", 1]]


def test_group_does_not_implicitly_truncate_results():
    table = {"columns": ["组", "值"], "rows": [[f"组{i}", i] for i in range(120)]}
    result = execute_operation(table, {"type": "group", "groupBy": "组", "column": "值", "aggregate": "sum"})
    assert len(result["table"]["rows"]) == 120
    assert len(result["chart"]["values"]) == 20
    assert result["table"]["rows"][-1] == ["组119", 119]


def test_operations_return_new_tables_without_mutating_input(dirty):
    before = copy.deepcopy(dirty)
    operations = [
        {"type": "overview"}, {"type": "quality"}, {"type": "deduplicate"},
        {"type": "deduplicate", "column": "区域"}, {"type": "drop_missing"},
        {"type": "drop_missing", "column": "金额"},
        {"type": "fill_missing", "column": "金额", "value": 99},
        {"type": "sort", "column": "金额", "order": "desc"},
        {"type": "filter", "column": "金额", "operator": "gt", "value": 0},
        {"type": "describe", "column": "金额"},
    ]
    for operation in operations:
        result = execute_operation(dirty, operation)
        assert result["table"] is not dirty
        if result["table"]["rows"]:
            result["table"]["rows"][0][0] = "修改结果"
        assert dirty == before


def test_cleaning_counts_and_stable_sort(dirty):
    assert len(execute_operation(dirty, {"type": "deduplicate"})["table"]["rows"]) == 5
    assert len(execute_operation(dirty, {"type": "drop_missing"})["table"]["rows"]) == 3
    filled = execute_operation(dirty, {"type": "fill_missing", "column": "金额", "value": 99})
    assert [r[1] for r in filled["table"]["rows"]] == [10, 99, 30, 30, 99, 0]
    ordered = execute_operation(dirty, {"type": "sort", "column": "金额", "order": "desc"})
    assert [r[1] for r in ordered["table"]["rows"]] == [30, 30, 10, 0, None, "  "]


def test_filter_excludes_missing_and_does_not_coerce_booleans():
    table = {"columns": ["值"], "rows": [[None], [""], [0], [1], ["1"], [True]]}
    assert execute_operation(table, {"type": "filter", "column": "值", "operator": "eq", "value": 1})["table"]["rows"] == [[1], ["1"]]
    with pytest.raises(ValueError, match="非数值"):
        execute_operation(table, {"type": "filter", "column": "值", "operator": "gt", "value": 0})


@pytest.mark.parametrize("operation", [
    {"type": "exec", "code": "print('danger')"},
    {"type": "overview", "code": "anything"},
    {"type": "sort", "column": "不存在"},
    {"type": "sort", "column": "金额", "order": "sideways"},
    {"type": "filter", "column": "金额", "operator": "gt", "value": "abc"},
    {"type": "fill_missing", "column": "金额", "value": " "},
    {"type": "fill_missing", "column": "金额", "value": float("nan")},
    {"type": "group", "groupBy": "区域", "column": "金额"},
    {"type": "overview", "limit": True},
    {"type": "overview", "limit": 20001},
])
def test_invalid_or_executable_operations_are_rejected(dirty, operation):
    with pytest.raises(ValueError):
        execute_operation(dirty, operation)


def test_numeric_aggregates_reject_dirty_values_instead_of_silently_dropping_them():
    table = {"columns": ["组", "金额"], "rows": [["A", 2], ["A", "oops"]]}
    with pytest.raises(ValueError, match="第 2 行"):
        execute_operation(table, {"type": "group", "groupBy": "组", "column": "金额", "aggregate": "sum"})


def test_explicit_limit_does_not_limit_calculation_input():
    table = {"columns": ["组", "值"], "rows": [["A", 1], ["B", 7], ["A", 2]]}
    result = execute_operation(table, {"type": "group", "groupBy": "组", "column": "值", "aggregate": "sum", "limit": 1})
    assert result["table"]["rows"] == [["A", 3]]
    assert "完整计算产生 2 行" in result["summary"]


def test_csv_preserves_quoted_lines_ids_and_chinese():
    content = '\ufeff编号,金额,说明\r\n00123,12.5,"第一行\n第二行"\r\n00999,0,"逗号,引号"\r\n'
    table = parse_file(content.encode(), "中文.CSV")["table"]
    assert table["rows"] == [["00123", 12.5, "第一行\n第二行"], ["00999", 0, "逗号,引号"]]
    assert parse_file("编号\t值\n001\t12\n".encode(), "data.tsv")["table"]["rows"] == [["001", 12]]


def test_csv_gb18030_and_duplicate_headers_are_supported():
    table = parse_file("区域,区域,区域_2,,__proto__\n华东,华南,华北,西部,安全\n".encode("gb18030"), "data.csv")["table"]
    assert table["columns"] == ["区域", "区域_2", "区域_2_2", "列4", "__proto__"]
    assert len(set(table["columns"])) == 5


def test_json_key_union_and_nested_cells():
    table = parse_file(json.dumps([{"A": 1, "__proto__": "安全"}, {"B": True}]).encode(), "data.json")["table"]
    assert table["columns"] == ["A", "__proto__", "B"]
    assert table["rows"] == [[1, "安全", None], [None, None, True]]
    with pytest.raises(ValueError, match="嵌套"):
        parse_file(b'[{"A": {"x": 2}}]', "data.json")
    with pytest.raises(ValueError, match="NaN"):
        parse_file(b'[{"A": NaN}]', "data.json")


@pytest.mark.parametrize("content,filename", [
    (b"", "data.csv"), (b"a,b\n", "data.csv"), (b"[]", "data.json"),
    (b"broken", "data.json"), (b"a,b\n\"unfinished", "data.csv"),
    (b"not zip", "data.xlsx"), (b"not xls", "data.xls"), (b"x", "data.exe"),
])
def test_empty_or_malformed_files_fail_clearly(content, filename):
    with pytest.raises(ValueError):
        parse_file(content, filename)


def test_import_row_column_and_byte_limits():
    with pytest.raises(ValueError, match="20,000"):
        parse_file(("值\n" + "1\n" * (MAX_ROWS + 1)).encode(), "data.csv")
    with pytest.raises(ValueError, match="100"):
        parse_file((",".join(f"c{i}" for i in range(MAX_COLUMNS + 1)) + "\n1\n").encode(), "data.csv")
    with pytest.raises(ValueError, match="10MB"):
        parse_file(b"x" * (10 * 1024 * 1024 + 1), "data.csv")
    assert len(parse_file(("值\n" + "1\n" * MAX_ROWS).encode(), "data.csv")["table"]["rows"]) == MAX_ROWS


def test_xlsx_sheet_switch_and_formulas_are_not_executed():
    buffer = workbook_bytes({"销售": [["地区", "金额"], ["华东", 12]], "另表": [["字段", "公式"], ["记录", "=1+1"]]})
    first = parse_file(buffer, "data.xlsx")
    second = parse_file(buffer, "data.xlsx", "另表")
    assert first["sheets"] == ["销售", "另表"]
    assert first["sheet"] == "销售"
    assert first["table"]["rows"] == [["华东", 12]]
    assert second["table"]["rows"] == [["记录", None]]
    with pytest.raises(ValueError, match="不存在"):
        parse_file(buffer, "data.xlsx", "未知")


def test_xlsx_dimension_limit():
    workbook = openpyxl.Workbook()
    workbook.active["A1"] = "字段"
    workbook.active.cell(MAX_ROWS + 2, 1, "超限")
    stream = io.BytesIO()
    workbook.save(stream)
    with pytest.raises(ValueError, match="20,000"):
        parse_file(stream.getvalue(), "limit.xlsx")


def test_xlsx_zip_expansion_and_xml_entity_attacks_are_rejected():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", "<workbook/>")
        archive.writestr("xl/oversized.xml", b"x" * (64 * 1024 * 1024 + 1))
    assert len(stream.getvalue()) < 1024 * 1024
    with pytest.raises(ValueError, match="解压"):
        parse_file(stream.getvalue(), "bomb.xlsx")
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", '<!DOCTYPE x [<!ENTITY x "boom">]><workbook/>')
    with pytest.raises(ValueError, match="实体"):
        parse_file(stream.getvalue(), "entity.xlsx")


def test_formula_injection_is_neutralized_in_all_exports():
    table = {"columns": ["=danger", "值"], "rows": [["=HYPERLINK(\"https://example.invalid\")", -12], ["  +SUM(1,2)", 0], ["@formula", 2], ["\t=2+2", 4]]}
    exported = json.loads(export_table(table, "json"))
    assert exported["columns"][0] == "'=danger"
    assert all(row[0].startswith("'") for row in exported["rows"])
    assert exported["rows"][0][1] == -12
    csv_rows = list(csv.reader(io.StringIO(export_table(table, "csv").decode("utf-8-sig"))))
    assert csv_rows[1][0].startswith("'=")
    workbook = openpyxl.load_workbook(io.BytesIO(export_table(table, "xlsx")), data_only=False)
    try:
        assert workbook.active["A2"].data_type == "s"
        assert workbook.active["A2"].value.startswith("'=")
        assert workbook.active["B2"].value == -12
    finally:
        workbook.close()


def test_all_normal_formats_roundtrip_without_losing_values():
    table = {"columns": ["编号", "金额", "区域"], "rows": [["001", 12.5, "华东"], ["002", 0, "华南"]]}
    for format in ("csv", "json", "xlsx"):
        assert parse_file(export_table(table, format), f"roundtrip.{format}")["table"] == table


def test_report_escapes_title_data_summary_and_steps():
    payload = '<script>alert("x")</script>'
    result = execute_operation({"columns": [payload], "rows": [[payload]]}, {"type": "overview"})
    result["summary"] = payload
    result["steps"][0]["detail"] = payload
    result["metrics"][0]["label"] = payload
    report = export_report(result, payload).decode()
    assert "<script>" not in report
    assert "&lt;script&gt;" in report
    assert "Content-Security-Policy" in report
    assert 'src="http' not in report


def test_local_intent_is_explicit_and_does_not_fake_model_capabilities():
    table = sample_table()
    assert infer_operation("按区域汇总销售额", table) == {"type": "group", "groupBy": "区域", "column": "销售额", "aggregate": "sum"}
    assert infer_operation("按销售额降序排序", table) == {"type": "sort", "column": "销售额", "order": "desc"}
    assert infer_operation("筛选销售额大于 10000", table) == {"type": "filter", "column": "销售额", "operator": "gt", "value": 10000}
    assert infer_operation("将销售额缺失值填充为 0", table) == {"type": "fill_missing", "column": "销售额", "value": 0}
    assert infer_operation("数据概览", table) == {"type": "overview"}
    with pytest.raises(ValueError, match="暂不支持"):
        infer_operation("预测明年销售额并训练一个神经网络", table)


@pytest.mark.parametrize("header,value", [
    ("文字", "长" * 32768),
    ("列" * 32768, "普通文字"),
    ("文字", "=" + "x" * 32766),  # the defensive apostrophe makes 32,768 characters
], ids=["long-value", "long-header", "escaped-formula-limit"])
def test_xlsx_rejects_long_strings_without_truncating_other_exports(header, value):
    table = {"columns": [header], "rows": [[value]]}
    with pytest.raises(ValueError, match="32,767.*CSV.*JSON"):
        export_table(table, "xlsx")
    expected = "'" + value if value.startswith("=") else value
    assert json.loads(export_table(table, "json"))["rows"][0][0] == expected
    csv_rows = list(csv.reader(io.StringIO(export_table(table, "csv").decode("utf-8-sig"))))
    assert csv_rows[0][0] == header
    assert csv_rows[1][0] == expected


def test_xlsx_preserves_exactly_32767_characters():
    value = "长" * 32767
    table = {"columns": ["文字"], "rows": [[value]]}
    workbook = openpyxl.load_workbook(io.BytesIO(export_table(table, "xlsx")), data_only=False)
    try:
        assert workbook.active["A2"].value == value
    finally:
        workbook.close()


def test_extreme_finite_means_do_not_overflow_or_serialize_nonfinite_numbers():
    table = {"columns": ["组", "金额"], "rows": [["A", 1e308], ["A", 1e308], ["A", None]]}
    profile = profile_table(table)
    assert profile["fields"][1]["mean"] == 1e308
    result = execute_operation(table, {"type": "group", "groupBy": "组", "column": "金额", "aggregate": "mean"})
    assert result["table"]["rows"] == [["A", 1e308]]
    # This raises if NaN or infinity leaks into either persisted API structure.
    json.dumps({"profile": profile, "result": result}, allow_nan=False)


@pytest.mark.parametrize("values,operation", [
    ([1e308, 1e308], {"type": "group", "groupBy": "组", "column": "金额", "aggregate": "sum"}),
    ([1e308, 1e308], {"type": "describe", "column": "金额"}),
    ([-1.7e308, 1.7e308], {"type": "describe", "column": "金额"}),
], ids=["sum-overflow", "describe-sum-overflow", "deviation-overflow"])
def test_unrepresentable_aggregate_or_deviation_fails_in_chinese(values, operation):
    table = {"columns": ["组", "金额"], "rows": [["A", value] for value in values]}
    with pytest.raises(ValueError, match="计算结果超出数值范围"):
        execute_operation(table, operation)
