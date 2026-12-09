# -*- coding: utf-8 -*-
import json
import os
import random
import shutil
import string
from pathlib import Path
import functools
import hashlib
import re
import traceback
from typing import Any
from urllib.parse import parse_qs, urlparse
from collections import OrderedDict
import execjs
from .logger import logger
import configparser
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

OptionalStr = str | None
OptionalDict = dict | None
_config_lock = threading.RLock()

# 文件名里的时间一律按东八区写，不跟运行机器的时区走（云电脑是 UTC）
FILENAME_TZ = timezone(timedelta(hours=8))


def filename_time(timestamp: float | None = None) -> str:
    """文件名用的时间，如 2026-12-09_08-30-00，东八区"""
    moment = datetime.fromtimestamp(time.time() if timestamp is None else timestamp, FILENAME_TZ)
    return moment.strftime("%Y-%m-%d_%H-%M-%S")


class Color:
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    RESET = "\033[0m"

    @staticmethod
    def print_colored(text, color):
        print(f"{color}{text}{Color.RESET}")


def trace_error_decorator(func: callable) -> callable:
    @functools.wraps(func)
    def wrapper(*args: list, **kwargs: dict) -> Any:
        try:
            return func(*args, **kwargs)
        except execjs.ProgramError:
            logger.warning('Failed to execute JS code. Please check if the Node.js environment')
        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            error_info = f"message: type: {type(e).__name__}, {str(e)} in function {func.__name__} at line: {error_line}"
            logger.error(error_info)
            return []

    return wrapper


def check_md5(file_path: str | Path) -> str:
    with open(file_path, 'rb') as fp:
        file_md5 = hashlib.md5(fp.read()).hexdigest()
    return file_md5


def dict_to_cookie_str(cookies_dict: dict) -> str:
    cookie_str = '; '.join([f"{key}={value}" for key, value in cookies_dict.items()])
    return cookie_str


def read_config_value(file_path: str | Path, section: str, key: str) -> str | None:
    config = configparser.RawConfigParser(interpolation=None)
    config.optionxform = str

    try:
        with _config_lock:
            config.read(file_path, encoding='utf-8-sig')
    except Exception as e:
        print(f"Error occurred while reading the configuration file: {e}")
        return None

    if section in config:
        if key in config[section]:
            return config[section][key]
        else:
            print(f"Key [{key}] does not exist in section [{section}].")
    else:
        print(f"Section [{section}] does not exist in the file.")

    return None


def update_config(file_path: str | Path, section: str, key: str, new_value: str) -> bool:
    path = Path(file_path)
    temp_path: Path | None = None

    try:
        if '\n' in new_value or '\r' in new_value:
            raise ValueError("Configuration values must not contain line breaks")

        with _config_lock:
            original_bytes = path.read_bytes()
            has_bom = original_bytes.startswith(b'\xef\xbb\xbf')
            content = original_bytes.decode('utf-8-sig' if has_bom else 'utf-8')
            lines = content.splitlines(keepends=True)

            current_section = None
            section_found = False
            key_found = False
            section_pattern = re.compile(r'^\s*\[([^]]+)]\s*(?:[#;].*)?$')
            key_pattern = re.compile(rf'^(\s*{re.escape(key)}\s*=\s*).*$')
            for index, line in enumerate(lines):
                line_without_ending = line.rstrip('\r\n')
                section_match = section_pattern.match(line_without_ending)
                if section_match:
                    current_section = section_match.group(1)
                    section_found = section_found or current_section == section
                    continue
                if current_section != section:
                    continue
                key_match = key_pattern.match(line_without_ending)
                if key_match:
                    line_ending = line[len(line_without_ending):]
                    lines[index] = f'{key_match.group(1)}{new_value}{line_ending}'
                    key_found = True
                    break

            if not section_found:
                print(f"Section [{section}] does not exist in the file.")
                return False
            if not key_found:
                print(f"Key [{key}] does not exist in section [{section}].")
                return False

            original_stat = path.stat()
            encoding = 'utf-8-sig' if has_bom else 'utf-8'

            with tempfile.NamedTemporaryFile(
                    mode='w', encoding=encoding, dir=path.parent,
                    prefix=f'.{path.name}.', suffix='.tmp', delete=False
            ) as configfile:
                temp_path = Path(configfile.name)
                configfile.write(''.join(lines))
                configfile.flush()
                os.fsync(configfile.fileno())

            os.chmod(temp_path, original_stat.st_mode)
            try:
                os.chown(temp_path, original_stat.st_uid, original_stat.st_gid)
            except (AttributeError, PermissionError):
                pass
            os.replace(temp_path, path)
            temp_path = None

        print(f"The value of {key} under [{section}] in the configuration file has been updated.")
        return True
    except Exception as e:
        print(f"Error occurred while updating the configuration file: {e}")
        return False
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()


def get_file_paths(directory: str) -> list:
    file_paths = []
    for root, dirs, files in os.walk(directory):
        for file in files:
            file_paths.append(os.path.join(root, file))
    return file_paths


def remove_emojis(text: str, replace_text: str = '') -> str:
    emoji_pattern = re.compile(
        "["
        "\U0001F1E0-\U0001F1FF"  # flags (iOS)
        "\U0001F300-\U0001F5FF"  # symbols & pictographs
        "\U0001F600-\U0001F64F"  # emoticons
        "\U0001F680-\U0001F6FF"  # transport & map symbols
        "\U0001F700-\U0001F77F"  # alchemical symbols
        "\U0001F780-\U0001F7FF"  # Geometric Shapes Extended
        "\U0001F800-\U0001F8FF"  # Supplemental Arrows-C
        "\U0001F900-\U0001F9FF"  # Supplemental Symbols and Pictographs
        "\U0001FA00-\U0001FA6F"  # Chess Symbols
        "\U0001FA70-\U0001FAFF"  # Symbols and Pictographs Extended-A
        "\U00002702-\U000027B0"  # Dingbats
        "]+",
        flags=re.UNICODE
    )
    return emoji_pattern.sub(replace_text, text)


def remove_duplicate_lines(file_path: str | Path) -> None:
    unique_lines = OrderedDict()
    text_encoding = 'utf-8-sig'
    with open(file_path, 'r', encoding=text_encoding) as input_file:
        for line in input_file:
            unique_lines[line.strip()] = None
    with open(file_path, 'w', encoding=text_encoding) as output_file:
        for line in unique_lines:
            output_file.write(line + '\n')


def check_disk_capacity(file_path: str | Path, show: bool = False) -> float:
    absolute_path = os.path.abspath(file_path)
    directory = os.path.dirname(absolute_path)
    disk_usage = shutil.disk_usage(directory)
    disk_root = Path(directory).anchor
    free_space_gb = disk_usage.free / (1024 ** 3)
    if show:
        print(f"{disk_root} Total: {disk_usage.total / (1024 ** 3):.2f} GB "
              f"Used: {disk_usage.used / (1024 ** 3):.2f} GB "
              f"Free: {free_space_gb:.2f} GB\n")
    return free_space_gb


def handle_proxy_addr(proxy_addr):
    if proxy_addr:
        if not proxy_addr.startswith('http'):
            proxy_addr = 'http://' + proxy_addr
    else:
        proxy_addr = None
    return proxy_addr


def generate_random_string(length: int) -> str:
    characters = string.ascii_uppercase + string.digits
    random_string = ''.join(random.choices(characters, k=length))
    return random_string


def jsonp_to_json(jsonp_str: str) -> OptionalDict:
    pattern = r'(\w+)\((.*)\);?$'
    match = re.search(pattern, jsonp_str)

    if match:
        _, json_str = match.groups()
        json_obj = json.loads(json_str)
        return json_obj
    else:
        raise Exception("No JSON data found in JSONP response.")


def replace_url(file_path: str | Path, old: str, new: str) -> None:
    with open(file_path, 'r', encoding='utf-8-sig') as f:
        content = f.read()
    if old in content:
        with open(file_path, 'w', encoding='utf-8-sig') as f:
            f.write(content.replace(old, new))


def get_query_params(url: str, param_name: OptionalStr) -> dict | list[str]:
    parsed_url = urlparse(url)
    query_params = parse_qs(parsed_url.query)

    if param_name is None:
        return query_params
    else:
        values = query_params.get(param_name, [])
        return values
