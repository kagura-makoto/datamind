"""Bounded tabular import and deterministic, non-executable analysis tools."""
from __future__ import annotations

import csv
import html
import io
import json
import math
import re
import statistics
import zipfile
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

MAX_ROWS = 20_000
MAX_COLUMNS = 100
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_UNPACKED_BYTES = 64 * 1024 * 1024
NUMERIC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
ALLOWED_TYPES = {"overview", "quality", "deduplicate", "drop_missing", "fill_missing", "sort", "filter", "group", "describe"}
OPERATIONS = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "type": {"type": "string", "enum": sorted(ALLOWED_TYPES)},
        "column": {"type": "string", "description": "必须精确匹配已有列名；filter/sort/fill_missing 必填"},
        "groupBy": {"type": "string", "description": "group 必填，精确匹配分组列"},
        "aggregate": {"enum": ["sum", "mean", "count", "min", "max"], "description": "group 必填，除 count 外 column 必填且必须为数值列"},
        "order": {"enum": ["asc", "desc"], "description": "sort 顺序，默认 asc；缺失值总在末尾"},
        "operator": {"enum": ["eq", "ne", "gt", "gte", "lt", "lte", "contains"], "description": "filter 必填；比较数值时不将缺失视为 0"},
        "value": {"type": ["string", "number", "boolean"], "description": "filter/fill_missing 必填"},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "description": "仅用户明确请求限制输出时使用；默认返回完整结果"},
    },
    "required": ["type"],
    "description": "仅允许固定的数据工具，不能执行代码。overview:概览；quality:逐列质量；deduplicate:整行或单列去重，保留首行；drop_missing:删除任一列或指定列缺失的行；fill_missing:指定列填值；sort:单列排序；filter:单条件筛选；group:单列分组聚合；describe:数值描述统计。空白值不计入数值统计。每次仅一个工具。",
}


def _missing(value):
    return value is None or isinstance(value, str) and not value.strip()


def _number(value):
    if isinstance(value, bool) or _missing(value):
        return None
    if isinstance(value, (int, float)):
        try:
            return value if math.isfinite(value) else None
        except OverflowError:
            return None
    if isinstance(value, str) and NUMERIC_RE.fullmatch(value.strip()):
        try:
            number = float(value.strip())
            return number if math.isfinite(number) else None
        except (ValueError, OverflowError):
            return None
    return None


def _cell(value):
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, (datetime, date)):
        if isinstance(value, datetime) and value.time().isoformat() == "00:00:00":
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, (int, float)):
        if _number(value) is None:
            raise ValueError("数据中包含超出范围的数值、NaN 或无穷大，请先修正。")
        return value
    raise ValueError("单元格只能包含文字、数字、布尔值或空值；请先展开 JSON 中的嵌套对象和数组。")


def _headers(values):
    if not values or len(values) > MAX_COLUMNS:
        raise ValueError(f"表格需要 1 至 {MAX_COLUMNS} 列。")
    names, used = [], set()
    for index, value in enumerate(values):
        base = str(value).strip() if value is not None else ""
        base = base or f"列{index + 1}"
        name, suffix = base, 2
        while name in used:
            name = f"{base}_{suffix}"
            suffix += 1
        used.add(name)
        names.append(name)
    return names


def _validate_table(table):
    if not isinstance(table, dict) or not isinstance(table.get("columns"), list) or not isinstance(table.get("rows"), list):
        raise ValueError("表格格式无效，应包含 columns 和 rows 数组。")
    columns, rows = table["columns"], table["rows"]
    if not 1 <= len(columns) <= MAX_COLUMNS or len(rows) > MAX_ROWS:
        raise ValueError(f"表格不能超过 {MAX_ROWS:,} 行、{MAX_COLUMNS} 列，且必须有表头。")
    if any(not isinstance(c, str) or not c.strip() for c in columns) or len(set(columns)) != len(columns):
        raise ValueError("列名必须是非空且不重复的文字。")
    for row in rows:
        if not isinstance(row, list) or len(row) != len(columns):
            raise ValueError("每行的单元格数量必须与表头一致。")
        for value in row:
            _cell(value)
    return columns, rows


def _from_matrix(matrix):
    iterator = iter(matrix)
    try:
        first = list(next(iterator))
    except StopIteration:
        raise ValueError("文件或工作表为空，请导入包含表头和数据的表格。") from None
    if not first or all(_missing(v) for v in first):
        raise ValueError("第一行必须是表头，不能全部为空。")
    rows, width = [], len(first)
    if width > MAX_COLUMNS:
        raise ValueError(f"表格最多支持 {MAX_COLUMNS} 列。")
    for row in iterator:
        values = list(row)
        width = max(width, len(values))
        if width > MAX_COLUMNS:
            raise ValueError(f"表格最多支持 {MAX_COLUMNS} 列。")
        if len(rows) >= MAX_ROWS:
            raise ValueError(f"表格最多支持 {MAX_ROWS:,} 行数据，请拆分后导入。")
        rows.append([_cell(v) for v in values])
    if not rows:
        raise ValueError("文件只有表头，没有可分析的数据行。")
    columns = _headers(first + [None] * (width - len(first)))
    return {"columns": columns, "rows": [r + [None] * (width - len(r)) for r in rows]}


def _check_xlsx_zip(buffer):
    try:
        with zipfile.ZipFile(io.BytesIO(buffer)) as archive:
            entries = archive.infolist()
            if len(entries) > 4096 or sum(i.file_size for i in entries) > MAX_UNPACKED_BYTES:
                raise ValueError("Excel 解压后的体积过大，请移除无用工作表或拆分文件。")
            names = [entry.filename for entry in entries]
            if len(names) != len(set(names)):
                raise ValueError("Excel 压缩包包含重复条目，无法安全读取。")
            if "[Content_Types].xml" not in names or "xl/workbook.xml" not in names:
                raise ValueError("文件不是有效的 .xlsx 工作簿。")
            total = 0
            for entry in entries:
                if entry.flag_bits & 1:
                    raise ValueError("不支持加密工作簿，请解除密码后再导入。")
                if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ValueError("Excel 使用了不支持的压缩格式。")
                if entry.is_dir():
                    continue
                # Stream and verify CRC and actual size, not only attacker-controlled metadata.
                with archive.open(entry) as source:
                    tail = b""
                    while chunk := source.read(1024 * 1024):
                        total += len(chunk)
                        if total > MAX_UNPACKED_BYTES:
                            raise ValueError("Excel 解压后的体积超过 64MB，请拆分后导入。")
                        if entry.filename.lower().endswith(".xml"):
                            scan = (tail + chunk).upper()
                            if b"<!DOCTYPE" in scan or b"<!ENTITY" in scan:
                                raise ValueError("Excel 含有不支持的 XML 实体定义，无法安全读取。")
                            tail = chunk[-16:]
    except ValueError:
        raise
    except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, NotImplementedError) as exc:
        raise ValueError("Excel 文件损坏或不是有效的 .xlsx 工作簿。") from exc


def _check_sheet_xml(buffer, worksheet_path):
    """Validate real cell positions before trusting optional worksheet dimensions."""
    try:
        with zipfile.ZipFile(io.BytesIO(buffer)) as archive, archive.open(worksheet_path) as source:
            for _, element in ElementTree.iterparse(source, events=("end",)):
                tag = element.tag.rsplit("}", 1)[-1]
                if tag == "c":
                    reference = element.get("r", "")
                    match = re.fullmatch(r"([A-Za-z]+)(\d+)", reference)
                    if not match:
                        raise ValueError("Excel 单元格坐标无效，无法安全读取。")
                    column_number = 0
                    for letter in match.group(1).upper():
                        column_number = column_number * 26 + ord(letter) - ord("A") + 1
                        if column_number > MAX_COLUMNS:
                            raise ValueError(f"工作表最多支持 {MAX_COLUMNS} 列。")
                    if int(match.group(2)) > MAX_ROWS + 1:
                        raise ValueError(f"工作表最多支持 {MAX_ROWS:,} 行数据。")
                elif tag == "row" and int(element.get("r", "0")) > MAX_ROWS + 1:
                    raise ValueError(f"工作表最多支持 {MAX_ROWS:,} 行数据。")
                element.clear()
    except ValueError:
        raise
    except (ElementTree.ParseError, DefusedXmlException, KeyError, zipfile.BadZipFile) as exc:
        raise ValueError("Excel 工作表结构损坏，无法读取。") from exc


def _decode_text(buffer):
    try:
        text = buffer.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = buffer.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise ValueError("文本编码无法识别，请另存为 UTF-8 格式后导入。") from exc
    if "\x00" in text:
        raise ValueError("文本包含无效字符，请另存为 UTF-8 格式后导入。")
    return text


def _csv_cell(value):
    # Preserve identifiers and leading zeroes; ordinary decimal cells become numbers.
    if NUMERIC_RE.fullmatch(value.strip()) and not re.match(r"^[+-]?0\d", value.strip()):
        number = _number(value)
        if number is not None:
            if re.fullmatch(r"[+-]?\d+", value.strip()) and len(value.strip().lstrip("+-")) <= 15:
                return int(value)
            if len(value.strip().replace(".", "").lstrip("+-")) <= 15:
                return number
    return value if value else None


def parse_file(buffer: bytes, filename: str, sheet=None):
    if not isinstance(buffer, (bytes, bytearray)) or not buffer:
        raise ValueError("上传文件为空，请选择有效文件。")
    if len(buffer) > MAX_FILE_BYTES:
        raise ValueError("文件不能超过 10MB，请拆分后导入。")
    if not isinstance(filename, str):
        raise ValueError("文件名无效。")
    extension = Path(filename).suffix.lower()
    if extension not in (".xlsx", ".xls", ".csv", ".tsv", ".json"):
        raise ValueError("支持的文件格式为 .xlsx、.xls、.csv、.tsv、.json。")
    if sheet is not None and not isinstance(sheet, str):
        raise ValueError("工作表名称必须是文字。")
    if extension in (".csv", ".tsv", ".json"):
        if sheet not in (None, "数据"):
            raise ValueError("指定的工作表不存在。")
        text = _decode_text(buffer)
        if extension == ".json":
            try:
                data = json.loads(text, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("JSON 不允许 NaN 或无穷大。")))
            except (json.JSONDecodeError, RecursionError) as exc:
                raise ValueError("JSON 格式错误，请使用对象数组、二维数组或 columns/rows 表格。") from exc
            if isinstance(data, dict) and isinstance(data.get("columns"), list) and isinstance(data.get("rows"), list):
                if any(not isinstance(row, list) for row in data["rows"]):
                    raise ValueError("JSON rows 的每一项必须是数组。")
                table = _from_matrix([data["columns"], *data["rows"]])
            elif isinstance(data, list) and data and all(isinstance(row, dict) for row in data):
                if len(data) > MAX_ROWS:
                    raise ValueError(f"表格最多支持 {MAX_ROWS:,} 行数据。")
                keys = list(dict.fromkeys(key for row in data for key in row))
                if len(keys) > MAX_COLUMNS:
                    raise ValueError(f"表格最多支持 {MAX_COLUMNS} 列。")
                table = _from_matrix([keys, *[[row.get(key) for key in keys] for row in data]])
            elif isinstance(data, list) and data and all(isinstance(row, list) for row in data):
                table = _from_matrix(data)
            elif data == []:
                raise ValueError("JSON 数组为空，没有可分析的数据。")
            else:
                raise ValueError("JSON 必须是对象数组、首行为表头的二维数组或 columns/rows 表格。")
        else:
            try:
                reader = csv.reader(io.StringIO(text, newline=""), delimiter="\t" if extension == ".tsv" else ",", strict=True)
                first = next(reader, None)
                if first is None:
                    raise ValueError("文件为空，没有可分析的数据。")
                def matrix():
                    yield first
                    for row in reader:
                        if row:  # physical blank lines are not records; all-empty records remain.
                            yield [_csv_cell(value) for value in row]
                table = _from_matrix(matrix())
            except csv.Error as exc:
                raise ValueError("CSV/TSV 格式错误，请检查分隔符、引号或过长的单元格。") from exc
        return {"table": table, "sheets": ["数据"], "sheet": "数据"}
    if extension == ".xlsx":
        _check_xlsx_zip(buffer)
        try:
            import openpyxl
            workbook = openpyxl.load_workbook(io.BytesIO(buffer), read_only=True, data_only=True, keep_links=False)
            try:
                names = workbook.sheetnames
                if not names:
                    raise ValueError("工作簿没有可读取的工作表。")
                chosen = names[0] if sheet is None else sheet
                if chosen not in names:
                    raise ValueError("指定的工作表不存在，请重新选择。")
                worksheet = workbook[chosen]
                if (worksheet.max_row or 0) > MAX_ROWS + 1 or (worksheet.max_column or 0) > MAX_COLUMNS:
                    raise ValueError(f"工作表不能超过 {MAX_ROWS:,} 行数据、{MAX_COLUMNS} 列；请移除远处的空白格式或拆分。")
                _check_sheet_xml(buffer, worksheet._worksheet_path)
                # Some exporters provide incomplete dimensions. Read all validated cells.
                worksheet.reset_dimensions()
                table = _from_matrix(worksheet.iter_rows(values_only=True))
                return {"table": table, "sheets": names, "sheet": chosen}
            finally:
                workbook.close()
        except ValueError:
            raise
        except ImportError as exc:
            raise ValueError("缺少 Excel 读取依赖 openpyxl，请按 README 安装依赖。") from exc
        except Exception as exc:
            raise ValueError("无法读取 Excel，请确认文件完整且未加密。") from exc
    try:
        import xlrd
        workbook = xlrd.open_workbook(file_contents=buffer, on_demand=True)
        try:
            names = workbook.sheet_names()
            if not names:
                raise ValueError("工作簿没有可读取的工作表。")
            chosen = names[0] if sheet is None else sheet
            if chosen not in names:
                raise ValueError("指定的工作表不存在，请重新选择。")
            worksheet = workbook.sheet_by_name(chosen)
            if worksheet.nrows > MAX_ROWS + 1 or worksheet.ncols > MAX_COLUMNS:
                raise ValueError(f"工作表不能超过 {MAX_ROWS:,} 行数据、{MAX_COLUMNS} 列。")
            def matrix():
                for row_index in range(worksheet.nrows):
                    row = []
                    for cell in worksheet.row(row_index):
                        if cell.ctype == xlrd.XL_CELL_DATE:
                            value = xlrd.xldate_as_datetime(cell.value, workbook.datemode)
                        elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                            value = bool(cell.value)
                        elif cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                            value = None
                        elif cell.ctype == xlrd.XL_CELL_ERROR:
                            value = xlrd.error_text_from_code.get(cell.value, "#ERROR")
                        else:
                            value = cell.value
                        row.append(value)
                    yield row
            return {"table": _from_matrix(matrix()), "sheets": names, "sheet": chosen}
        finally:
            workbook.release_resources()
    except ValueError:
        raise
    except ImportError as exc:
        raise ValueError("缺少旧版 Excel 读取依赖 xlrd，请按 README 安装依赖。") from exc
    except Exception as exc:
        raise ValueError("无法读取 .xls 文件，请确认文件完整、未加密，或另存为 .xlsx。") from exc


def _key(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _field_type(values):
    present = [v for v in values if not _missing(v)]
    if not present:
        return "empty"
    if all(isinstance(v, bool) for v in present):
        return "boolean"
    if all(_number(v) is not None for v in present):
        return "number"
    if all(isinstance(v, str) for v in present):
        if all(re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T.*)?", v) for v in present):
            return "date"
        return "text"
    return "mixed"


def _finite_stat(value):
    if value is None:
        return None
    try:
        finite = math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        finite = False
    if not finite:
        raise ValueError("计算结果超出数值范围，请缩小数据数值后重试。")
    return value


def _stat(function, values):
    try:
        return _finite_stat(function(values))
    except (OverflowError, ValueError) as exc:
        raise ValueError("计算结果超出数值范围，请缩小数据数值后重试。") from exc


def _mean(values):
    # statistics.mean sums exact ratios; fmean can overflow even when the mean is finite.
    return _stat(statistics.mean, values)


def profile_table(table):
    columns, rows = _validate_table(table)
    fields, missing_cells = [], 0
    for index, column in enumerate(columns):
        values = [row[index] for row in rows]
        present = [v for v in values if not _missing(v)]
        field_type = _field_type(values)
        missing = len(rows) - len(present)
        field = {"name": column, "type": field_type, "missing": missing, "unique": len({_key(v) for v in present})}
        if field_type == "number":
            numbers = [_number(v) for v in present]
            field.update(min=min(numbers), max=max(numbers), mean=_mean(numbers))
        fields.append(field)
        missing_cells += missing
    return {"rowCount": len(rows), "columnCount": len(columns), "missingCells": missing_cells,
            "duplicateRows": len(rows) - len({_key(row) for row in rows}), "fields": fields}


def sample_table():
    values = [[12600, 10000, 8800, 6200], [14000, 11200, 9800, 7000], [16000, 13600, 11000, 8200]]
    rows = []
    for month_index, amounts in enumerate(values):
        for region_index, amount in enumerate(amounts):
            number = len(rows) + 1
            rows.append([f"ORD-{number:04d}", f"2026-{month_index + 7:02d}-{region_index + 12:02d}",
                         ["华东", "华南", "华北", "西部"][region_index], ["专业版", "团队版", "专业版", "基础版"][region_index], amount])
    return {"columns": ["订单编号", "日期", "区域", "产品", "销售额"], "rows": rows}


def _numeric_column(table, column):
    index = table["columns"].index(column)
    values = []
    for number, row in enumerate(table["rows"], 1):
        if _missing(row[index]):
            continue
        value = _number(row[index])
        if value is None:
            raise ValueError(f"「{column}」第 {number} 行包含非数值内容，不能进行数值计算。")
        values.append(value)
    return values


def _validate_operation(operation, table):
    if not isinstance(operation, dict) or not isinstance(operation.get("type"), str) or operation["type"] not in ALLOWED_TYPES:
        raise ValueError("不支持此操作；请选择概览、质量检查、去重、缺失处理、排序、筛选、分组或描述统计。")
    kind = operation["type"]
    allowed = {"type", "limit"} | {
        "overview": set(), "quality": set(), "deduplicate": {"column"}, "drop_missing": {"column"},
        "fill_missing": {"column", "value"}, "sort": {"column", "order"},
        "filter": {"column", "operator", "value"}, "group": {"column", "groupBy", "aggregate"}, "describe": {"column"},
    }[kind]
    if set(operation) - allowed:
        raise ValueError("该操作包含不支持的参数：" + "、".join(sorted(set(operation) - allowed)))
    for name in ("column", "groupBy"):
        if name in operation and (not isinstance(operation[name], str) or operation[name] not in table["columns"]):
            raise ValueError(f"找不到指定列「{str(operation[name])[:100]}」，请使用表格中的完整列名。")
    if kind in ("fill_missing", "sort", "filter") and "column" not in operation:
        raise ValueError("此操作必须指定 column 列名。")
    if "limit" in operation and (type(operation["limit"]) is not int or not 1 <= operation["limit"] <= MAX_ROWS):
        raise ValueError(f"limit 必须是 1 至 {MAX_ROWS} 的整数。")
    if kind in ("fill_missing", "filter"):
        value = operation.get("value")
        if not isinstance(value, (str, int, float, bool)) or isinstance(value, (int, float)) and not isinstance(value, bool) and _number(value) is None:
            raise ValueError("此操作必须提供有效的 value（文字、数字或布尔值）。")
        if kind == "fill_missing" and _missing(value):
            raise ValueError("填充值不能为空，请指定一个实际值。")
    if kind == "sort" and operation.get("order", "asc") not in ("asc", "desc"):
        raise ValueError("排序顺序只能是 asc 或 desc。")
    if kind == "filter" and operation.get("operator") not in ("eq", "ne", "gt", "gte", "lt", "lte", "contains"):
        raise ValueError("筛选需要 operator：eq、ne、gt、gte、lt、lte 或 contains。")
    if kind == "group":
        if "groupBy" not in operation or operation.get("aggregate") not in ("sum", "mean", "count", "min", "max"):
            raise ValueError("分组需要指定 groupBy 列和 aggregate（sum、mean、count、min、max）。")
        if operation["aggregate"] != "count" and "column" not in operation:
            raise ValueError("数值聚合需要指定 column 列名。")


def _sum(values):
    try:
        return _finite_stat(math.fsum(values))
    except (OverflowError, ValueError) as exc:
        raise ValueError("计算结果超出数值范围，请缩小数据数值后重试。") from exc


def execute_operation(table, operation):
    columns, original = _validate_table(table)
    _validate_operation(operation, table)
    operation = dict(operation)
    kind = operation["type"]
    rows = [list(row) for row in original]
    result_columns = list(columns)
    profile = profile_table(table)
    metrics, chart = [], None
    steps = [{"label": "读取数据", "detail": f"读取全部 {len(rows):,} 行、{len(columns)} 列；原始数据保持不变。"}]
    column = operation.get("column")
    index = columns.index(column) if column is not None else None
    title, summary = "", ""
    if kind == "overview":
        title = "数据概览"
        summary = f"共 {len(rows):,} 行、{len(columns)} 列；发现 {profile['missingCells']} 个缺失单元格、{profile['duplicateRows']} 条重复记录。"
        metrics = [{"label": "数据行数", "value": len(rows)}, {"label": "字段数量", "value": len(columns)},
                   {"label": "缺失单元格", "value": profile["missingCells"]}, {"label": "重复记录", "value": profile["duplicateRows"]}]
    elif kind == "quality":
        title = "数据质量检查"
        result_columns = ["字段", "类型", "缺失数量", "缺失比例", "唯一值数量"]
        rows = [[f["name"], f["type"], f["missing"], f"{f['missing'] / len(original):.1%}" if original else "0.0%", f["unique"]] for f in profile["fields"]]
        summary = f"逐列检查完成：{profile['missingCells']} 个缺失单元格、{profile['duplicateRows']} 条完全重复记录。空白文字也按缺失计算。"
        metrics = [{"label": "缺失单元格", "value": profile["missingCells"]}, {"label": "重复记录", "value": profile["duplicateRows"]}]
    elif kind == "deduplicate":
        title, seen, kept = "去除重复记录", set(), []
        for row in rows:
            key = _key(row[index] if index is not None else row)
            if key not in seen:
                kept.append(row)
                seen.add(key)
        removed = len(rows) - len(kept)
        rows = kept
        summary = f"按{'「' + column + '」列' if column else '所有列'}去重，保留首次出现的记录；移除 {removed} 行，剩余 {len(rows)} 行。"
        metrics = [{"label": "移除重复行", "value": removed}, {"label": "保留行数", "value": len(rows)}]
    elif kind == "drop_missing":
        title = "删除缺失记录"
        rows = [row for row in rows if not (_missing(row[index]) if index is not None else any(_missing(v) for v in row))]
        removed = len(original) - len(rows)
        summary = f"删除{'「' + column + '」列' if column else '任意列'}含缺失值的 {removed} 行，保留 {len(rows)} 行。"
        metrics = [{"label": "删除行数", "value": removed}, {"label": "保留行数", "value": len(rows)}]
    elif kind == "fill_missing":
        title = "填充缺失值"
        filled = 0
        for row in rows:
            if _missing(row[index]):
                row[index] = operation["value"]
                filled += 1
        summary = f"已将「{column}」列的 {filled} 个缺失值填充为 {operation['value']}。"
        metrics = [{"label": "填充单元格", "value": filled}, {"label": "数据行数", "value": len(rows)}]
    elif kind == "sort":
        title = "数据排序"
        present = [r for r in rows if not _missing(r[index])]
        absent = [r for r in rows if _missing(r[index])]
        numeric = all(_number(r[index]) is not None for r in present)
        present.sort(key=lambda r: _number(r[index]) if numeric else str(r[index]).casefold(), reverse=operation.get("order", "asc") == "desc")
        rows = present + absent
        summary = f"按「{column}」{'降序' if operation.get('order') == 'desc' else '升序'}排列全部 {len(rows)} 行，缺失值放在末尾。"
    elif kind == "filter":
        title = "数据筛选"
        operator, value = operation["operator"], operation["value"]
        if operator in ("gt", "gte", "lt", "lte"):
            target = _number(value)
            if target is None:
                raise ValueError("大于/小于筛选必须提供有效的数值。")
            _numeric_column(table, column)
        elif operator == "contains" and not isinstance(value, str):
            raise ValueError("包含筛选的 value 必须是文字。")
        def matches(cell):
            if _missing(cell):
                return False
            if operator == "contains":
                return value.casefold() in str(cell).casefold()
            if operator in ("eq", "ne"):
                equal = type(cell) is type(value) and cell == value
                if _number(cell) is not None and _number(value) is not None:
                    equal = _number(cell) == _number(value)
                return equal if operator == "eq" else not equal
            number = _number(cell)
            return {"gt": number > target, "gte": number >= target, "lt": number < target, "lte": number <= target}[operator]
        rows = [r for r in rows if matches(r[index])]
        summary = f"对「{column}」执行 {operator} {value} 筛选，匹配 {len(rows)} / {len(original)} 行；缺失值不参与比较。"
        metrics = [{"label": "匹配记录", "value": len(rows)}, {"label": "输入记录", "value": len(original)}]
    elif kind == "group":
        title, grouped = "分组汇总", {}
        group_index = columns.index(operation["groupBy"])
        aggregate = operation["aggregate"]
        if aggregate != "count":
            _numeric_column(table, column)
        for row in rows:
            group_value = None if _missing(row[group_index]) else row[group_index]
            key = _key(group_value)
            if key not in grouped:
                grouped[key] = [group_value, []]
            grouped[key][1].append(row[index] if index is not None else 1)
        output = []
        label = {"sum": "合计", "mean": "平均值", "count": "数量", "min": "最小值", "max": "最大值"}[aggregate]
        metric_name = f"{column}_{label}" if column else "记录数量"
        for group_value, raw in grouped.values():
            values = [v for v in raw if not _missing(v)]
            if aggregate == "count":
                value = len(values)
            else:
                values = [_number(v) for v in values]
                value = None if not values else {"sum": _sum, "mean": _mean, "min": min, "max": max}[aggregate](values)
            output.append([group_value, value])
        result_columns, rows = _headers([operation["groupBy"], metric_name]), output
        chart_rows = [row for row in rows if isinstance(row[1], (int, float))][:20]
        chart = {"type": "bar", "labels": ["（缺失）" if r[0] is None else str(r[0]) for r in chart_rows], "values": [r[1] for r in chart_rows], "label": metric_name}
        summary = f"按「{operation['groupBy']}」分为 {len(rows)} 组，计算{('「' + column + '」') if column else '记录'}的{label}。数值计算忽略缺失值；全部缺失的数值组保留空结果。"
        if len(chart_rows) < len(rows):
            summary += "图表展示前 20 个有数值的组，完整分组见结果表。"
        metrics = [{"label": "分组数量", "value": len(rows)}, {"label": "输入记录", "value": len(original)}]
    else:
        title = "描述统计"
        selected = [column] if column else [f["name"] for f in profile["fields"] if f["type"] == "number"]
        if not selected:
            raise ValueError("没有可计算的数值列，请检查数据类型或指定数值列。")
        rows = []
        for name in selected:
            values = _numeric_column(table, name)
            rows.append([name, len(values), len(original) - len(values), min(values) if values else None, max(values) if values else None,
                         _sum(values) if values else None, _mean(values) if values else None,
                         _stat(statistics.median, values) if values else None,
                         _stat(statistics.stdev, values) if len(values) > 1 else None])
        result_columns = ["字段", "有效数", "缺失数", "最小值", "最大值", "总和", "均值", "中位数", "样本标准差"]
        summary = f"完成 {len(selected)} 个数值字段的描述统计。缺失值不计入均值等计算；样本标准差采用 n−1，自由度不足时留空。"
    steps.append({"label": title, "detail": summary})
    count_before_limit = len(rows)
    if "limit" in operation:
        rows = rows[:operation["limit"]]
        if len(rows) < count_before_limit:
            note = f"按指定 limit 保留前 {len(rows)} 行（完整计算产生 {count_before_limit} 行）。"
            summary += note
            steps.append({"label": "限制输出", "detail": note})
    if not metrics:
        metrics = [{"label": "结果行数", "value": len(rows)}, {"label": "结果字段", "value": len(result_columns)}]
    steps.append({"label": "生成结果", "detail": f"输出 {len(rows):,} 行，可导出 Excel、CSV、JSON 或 HTML 报告。"})
    return {"title": title, "summary": summary, "table": {"columns": result_columns, "rows": rows}, "chart": chart,
            "metrics": metrics, "steps": steps, "operation": operation}


def infer_operation(prompt, table):
    columns, _ = _validate_table(table)
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("请输入数据处理需求。")
    text = prompt.strip()
    if len(text) > 4000:
        raise ValueError("需求不能超过 4000 字符。")
    lowered = text.lower()
    mentioned = sorted([c for c in columns if c in text], key=lambda c: text.find(c))
    profile = profile_table(table)
    numeric = [f["name"] for f in profile["fields"] if f["type"] == "number"]
    if re.search(r"去重|删除重复|移除重复|deduplicat", lowered):
        return {"type": "deduplicate", **({"column": mentioned[0]} if mentioned else {})}
    if re.search(r"删除.*(?:缺失|空值)|移除.*(?:缺失|空值)|drop.?missing", lowered):
        return {"type": "drop_missing", **({"column": mentioned[0]} if mentioned else {})}
    if re.search(r"填充|填补|fill.?missing", lowered):
        if len(mentioned) != 1:
            raise ValueError("填充缺失值时，请写明一个列名和填充值，例如：将销售额缺失值填充为 0。")
        match = re.search(r"(?:填充为|填补为|填为|替换为|填充成)\s*[\"'“]?(.*?)[\"'”]?[。！!]?\s*$", text)
        if not match or not match.group(1).strip():
            raise ValueError("请明确填充值，例如：将销售额缺失值填充为 0。")
        raw = match.group(1).strip().strip('"\'“”')
        return {"type": "fill_missing", "column": mentioned[0], "value": _csv_cell(raw)}
    if re.search(r"质量|缺失|空值|quality", lowered):
        return {"type": "quality"}
    if re.search(r"排序|降序|升序|sort", lowered):
        if len(mentioned) != 1:
            raise ValueError("请指定一个排序列，例如：按销售额降序排序。")
        return {"type": "sort", "column": mentioned[0], "order": "desc" if re.search(r"降序|从大到小|desc", lowered) else "asc"}
    if re.search(r"筛选|过滤|大于|小于|等于|包含|filter", lowered):
        if len(mentioned) != 1:
            raise ValueError("请指定一个筛选列，例如：筛选销售额大于 10000。")
        comparison = re.search(r"(大于等于|小于等于|不等于|等于|大于|小于|包含|>=|<=|!=|=|>|<)\s*[\"'“]?(.*?)[\"'”]?[。！!]?\s*$", text)
        if not comparison:
            raise ValueError("请明确筛选条件，例如：筛选区域等于华东，或销售额大于 10000。")
        mapping = {"大于等于": "gte", "小于等于": "lte", "不等于": "ne", "等于": "eq", "大于": "gt", "小于": "lt", "包含": "contains", ">=": "gte", "<=": "lte", "!=": "ne", "=": "eq", ">": "gt", "<": "lt"}
        raw = comparison.group(2).strip().strip('"\'“”')
        operator = mapping[comparison.group(1)]
        return {"type": "filter", "column": mentioned[0], "operator": operator, "value": raw if operator == "contains" else _csv_cell(raw)}
    if re.search(r"按|分组|各|group", lowered) and re.search(r"汇总|合计|总和|求和|均值|平均|数量|计数|最大|最小|sum|mean|count|group", lowered):
        group_by = next((c for c in mentioned if re.search(r"(?:按|各)\s*[「\"']?" + re.escape(c), text)), None)
        group_by = group_by or next((c for c in mentioned if c not in numeric), None)
        if not group_by:
            raise ValueError("请明确分组列，例如：按区域汇总销售额。")
        aggregate = "count" if re.search(r"数量|计数|count", lowered) else "mean" if re.search(r"均值|平均|mean", lowered) else "max" if re.search(r"最大|max", lowered) else "min" if re.search(r"最小|min", lowered) else "sum"
        target = next((c for c in mentioned if c != group_by and c in numeric), None)
        if aggregate != "count" and target is None:
            raise ValueError("请明确数值列，例如：按区域汇总销售额。")
        return {"type": "group", "groupBy": group_by, "aggregate": aggregate, **({"column": target} if target else {})}
    if re.search(r"描述统计|统计摘要|describe|均值|平均|中位数|标准差|总和|合计", lowered):
        return {"type": "describe", **({"column": mentioned[0]} if len(mentioned) == 1 else {})}
    if re.fullmatch(r"(?:请)?(?:帮我)?(?:查看|生成|分析)?(?:一下)?(?:数据)?(?:概览|总览|概况|基本情况|overview)[。！!\s]*", lowered) or lowered in ("分析数据", "数据分析", "分析这份数据", "分析一下数据", "overview"):
        return {"type": "overview"}
    raise ValueError("本地工具暂不支持这条需求。可输入：数据概览、质量检查、去重、按销售额降序排序、筛选销售额大于 10000、按区域汇总销售额。复杂需求请配置 API 并切换智能体模式。")


def _export_cell(value):
    if isinstance(value, str) and (value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n"))):
        return "'" + value
    return value


def export_table(table, format):
    columns, rows = _validate_table(table)
    if format not in ("xlsx", "csv", "json"):
        raise ValueError("导出格式仅支持 xlsx、csv、json。")
    safe_columns = [_export_cell(c) for c in columns]
    safe_rows = [[_export_cell(value) for value in row] for row in rows]
    if format == "json":
        return json.dumps({"columns": safe_columns, "rows": safe_rows}, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    if format == "csv":
        output = io.StringIO(newline="")
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(safe_columns)
        writer.writerows(safe_rows)
        return ("\ufeff" + output.getvalue()).encode("utf-8")
    # openpyxl silently truncates longer strings while constructing cells. Check after
    # formula escaping, which can add one character, and before creating a workbook.
    if any(isinstance(value, str) and len(value) > 32767 for row in [safe_columns, *safe_rows] for value in row):
        raise ValueError("Excel 单元格最多支持 32,767 个字符，当前数据包含超长文字；请改用 CSV 或 JSON 导出，避免内容被截断。")
    try:
        import openpyxl
        from openpyxl.cell import WriteOnlyCell
        workbook = openpyxl.Workbook(write_only=True)
        worksheet = workbook.create_sheet("数据结果")
        for row in [safe_columns, *safe_rows]:
            output_row = []
            for value in row:
                cell = WriteOnlyCell(worksheet, value=value)
                if isinstance(value, str):
                    # Explicit string type also prevents Excel formulas and error literals.
                    cell.data_type = "s"
                output_row.append(cell)
            worksheet.append(output_row)
        stream = io.BytesIO()
        workbook.save(stream)
        return stream.getvalue()
    except ImportError as exc:
        raise ValueError("缺少 Excel 导出依赖 openpyxl，请安装依赖后重试。") from exc
    except Exception as exc:
        raise ValueError("Excel 导出失败，可能包含 Excel 不支持的控制字符；可尝试 JSON 导出。") from exc


def export_report(result, task_title):
    if not isinstance(result, dict) or "table" not in result:
        raise ValueError("报告需要有效的分析结果。")
    columns, rows = _validate_table(result["table"])
    def esc(value):
        return html.escape("" if value is None else str(value), quote=True)
    title = esc(task_title or "数据分析报告")
    cards = "".join(f'<article><small>{esc(metric.get("label", ""))}</small><strong>{esc(metric.get("value", ""))}</strong></article>' for metric in result.get("metrics", []))
    steps = "".join(f'<li><b>{esc(step.get("label", ""))}</b><p>{esc(step.get("detail", ""))}</p></li>' for step in result.get("steps", []))
    head = "".join(f"<th>{esc(column)}</th>" for column in columns)
    body = "".join("<tr>" + "".join(f"<td>{esc(value)}</td>" for value in row) + "</tr>" for row in rows)
    document = f'''<!doctype html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><title>{title}</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#f4f7fb;color:#183149;font:15px/1.65 system-ui,-apple-system,"Microsoft YaHei",sans-serif}}main{{max-width:1180px;margin:42px auto;padding:36px;background:white;border:1px solid #dde6ef;border-radius:18px}}h1{{font-size:30px;margin:8px 0}}h2{{font-size:21px;margin-top:32px}}.eyebrow{{color:#078779;font-weight:700;letter-spacing:2px}}.cards{{display:flex;gap:14px;flex-wrap:wrap;margin:28px 0}}article{{flex:1;min-width:140px;background:#eff7f6;padding:20px;border-radius:12px}}small{{display:block;color:#526679}}strong{{display:block;font-size:27px}}.table-wrap{{overflow:auto}}table{{border-collapse:collapse;width:100%;font-size:13px}}th,td{{padding:11px 14px;border:1px solid #dce6ef;text-align:left;white-space:pre-wrap;word-break:break-word}}th{{background:#eff4f8}}tbody tr:nth-child(even){{background:#fafcfe}}footer{{margin-top:28px;font-size:12px;color:#617287}}li p{{margin:4px 0 16px}}@media(max-width:700px){{main{{margin:0;padding:20px;border-radius:0}}}}@media print{{body{{background:white}}main{{margin:0;border:0;padding:0}}th{{display:table-cell}}tr{{break-inside:avoid}}}}
</style></head><body><main><div class="eyebrow">DATAMIND · 分析报告</div><h1>{title}</h1><h2>{esc(result.get("title", "分析结果"))}</h2><p>{esc(result.get("summary", ""))}</p><section class="cards">{cards}</section><h2>处理步骤</h2><ol>{steps}</ol><h2>完整结果 · {len(rows):,} 行</h2><div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div><footer>由 DataMind 生成。报告包含完整结果，原始数据未被修改。数据中的文本仅用于展示。</footer></main></body></html>'''
    return document.encode("utf-8")
