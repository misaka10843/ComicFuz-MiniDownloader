import argparse
import json
import os
import random
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from dotenv import load_dotenv
from google.protobuf.message import DecodeError
from requests import RequestException
from requests.adapters import HTTPAdapter
from rich import print
from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn


import fuz_pb2
from cp_cbz import package_cbz

console = Console()


class ComicFuzExtractor:
    API_HOST = "https://api.comic-fuz.com"
    IMG_HOST = "https://img.comic-fuz.com"
    SITE_HOST = "https://comic-fuz.com"
    USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/126.0.0.0 Safari/537.36 Edg/126.0.0.0")
    SESSION_COOKIE = "fuz_session_key"

    SIGN_IN_PATH = "/v1/sign_in"
    MYPAGE_PATH = "/v1/web_mypage"
    STORE_PATH = "/v1/store_3"
    ISSUE_DETAIL_PATH = "/v1/magazine_issue_detail"
    VIEWER_PATH = "/v1/magazine_viewer_3"

    MAGAZINE_FILTER = "まんがタイムきらら"
    HISTORY_FILE = "store_data.json"
    HISTORY_VERSION = 2
    MAGAZINE_DIRS = {
        'まんがタイムきらら': "MangaTimeKirara",
        'まんがタイムきららMAX': "MangaTimeKiraraMax",
        'まんがタイムきららキャラット': "MangaTimeKiraraCarat",
        'まんがタイムきららフォワード': "MangaTimeKiraraForward",
    }

    TIMEOUT = (10, 120)
    RETRIES = 3

    def __init__(self,
                 output_dir: str,
                 user_email: str,
                 password: str,
                 token_file: str,
                 proxy: str,
                 magazine: str,
                 compress: bool = False,
                 check_update: bool = False,
                 history_file: str = None,
                 threads: int = 4):
        self.output_dir = output_dir
        self.user_email = user_email
        self.password = password
        self.token_file = token_file
        self.magazine = magazine
        self.compress = compress
        self.check_update = check_update
        self.history_file = history_file or self.HISTORY_FILE
        self.threads = max(1, int(threads))

        self.session = requests.Session()
        self.session.headers.update({
            "user-agent": self.USER_AGENT,
            "origin": self.SITE_HOST,
            "referer": self.SITE_HOST + "/",
        })
        if proxy:
            self.session.proxies.update({'http': f'http://{proxy}', 'https': f'http://{proxy}'})
        adapter = HTTPAdapter(pool_connections=self.threads, pool_maxsize=self.threads)
        self.session.mount("https://", adapter)

        os.makedirs(self.output_dir, exist_ok=True)
        self.history = self.load_history()
        self.token = self.get_session()

    def run(self):
        try:
            if self.check_update:
                self.check_and_update()
            elif self.magazine:
                self.download_magazines()
            else:
                raise SystemExit("没有指定 --magazine，也没有开启 CHECK_UPDATE")
        finally:
            self.save_history()

    def get_session(self) -> str:
        if self.token_file and os.path.exists(self.token_file):
            with open(self.token_file) as f:
                token = f.read().strip()
            if token and self.check_sign(token):
                return token
        return self.sign()

    def use_token(self, token: str):
        self.token = token
        self.session.cookies.set(self.SESSION_COOKIE, token, domain="comic-fuz.com")
        self.session.cookies.set("is_logged_in", "true", domain="comic-fuz.com")

    def sign(self) -> str:
        self.session.cookies.clear()

        body = fuz_pb2.SignInRequest()
        body.deviceInfo.deviceType = fuz_pb2.DeviceInfo.DeviceType.BROWSER
        body.email = self.user_email
        body.password = self.password

        res = fuz_pb2.SignInResponse()
        res.ParseFromString(self.post(self.SIGN_IN_PATH, body))
        if not res.success:
            raise SystemExit("登录失败，请检查账号密码")

        token = self.session.cookies.get(self.SESSION_COOKIE)
        if not token:
            raise SystemExit("登录成功但没有返回会话凭据")
        self.use_token(token)
        if self.token_file:
            with open(self.token_file, "w") as f:
                f.write(token)
            print(f"[bold green]会话凭据已保存到 {self.token_file}")
        return token

    def check_sign(self, token: str) -> bool:
        self.use_token(token)
        content = self.post(self.MYPAGE_PATH, None, fatal=False)
        if content is None:
            return False
        res = fuz_pb2.WebMypageResponse()
        try:
            res.ParseFromString(content)
        except DecodeError:
            return False
        if res.mailAddress:
            print(f"[#FFB6C1]Login as: {res.mailAddress}")
            return True
        return False

    def request(self, method: str, url: str, fatal: bool = True, **kwargs):
        for attempt in range(1, self.RETRIES + 1):
            try:
                response = self.session.request(method, url, timeout=self.TIMEOUT, **kwargs)
                response.raise_for_status()
                return response
            except RequestException as e:
                if attempt == self.RETRIES:
                    if fatal:
                        raise SystemExit(f"请求失败，已重试{self.RETRIES}次: {e}")
                    print(f"[bold yellow]请求失败: {url} ({e})")
                    return None
                time.sleep(2)
        return None

    def post(self, path: str, message=None, fatal: bool = True):
        data = message.SerializeToString() if message is not None else b""
        response = self.request("POST", self.API_HOST + path, fatal=fatal, data=data)
        return None if response is None else response.content

    def get_store_index(self):
        """商店中每本被追踪杂志的最新一期"""
        body = fuz_pb2.BookStorePageRequest()
        body.deviceInfo.deviceType = fuz_pb2.DeviceInfo.DeviceType.BROWSER

        index = fuz_pb2.BookStorePage()
        index.ParseFromString(self.post(self.STORE_PATH, body))

        latest = {}
        for section in index.info.nested_message3:
            for detail in section.details:
                name = str(detail.magazineName)
                if self.MAGAZINE_FILTER not in name:
                    continue
                item = {
                    'id': int(detail.id),
                    'date': str(detail.updateDate1[:-3]),
                    'issue': str(detail.date),
                    'name': name,
                }
                if name not in latest or item['id'] > latest[name]['id']:
                    latest[name] = item
        return [latest[name] for name in sorted(latest)]

    def get_magazine_issues(self, magazine_issue_id: int) -> list:
        """指定期号所属杂志的近期期号列表（含最新一期）

        商店只给出每本杂志的最新一期，漏掉的期号只能从这里补回来。
        """
        body = fuz_pb2.MagazineIssueDetailRequest()
        body.deviceInfo.deviceType = fuz_pb2.DeviceInfo.DeviceType.BROWSER
        body.magazineIssueId = magazine_issue_id

        content = self.post(self.ISSUE_DETAIL_PATH, body, fatal=False)
        if content is None:
            print("[bold yellow]获取杂志期号列表失败，将只检查最新一期")
            return []
        detail = fuz_pb2.MagazineIssueDetailResponse()
        try:
            detail.ParseFromString(content)
        except DecodeError:
            print("[bold yellow]无法解析杂志期号列表，将只检查最新一期")
            return []

        return [{
            'id': int(issue.magazineIssueId),
            'issue': str(issue.magazineIssueName),
            'date': str(issue.updatedDate),
            'name': str(issue.magazineName) or str(detail.magazineName),
        } for issue in detail.issues]

    def get_magazine_index(self, magazine_issue_id: int):
        body = fuz_pb2.MagazineViewer2Request()
        body.deviceInfo.deviceType = fuz_pb2.DeviceInfo.DeviceType.BROWSER
        body.magazineIssueId = magazine_issue_id
        body.viewerMode.imageQuality = fuz_pb2.ViewerMode.ImageQuality.HIGH

        content = self.post(self.VIEWER_PATH, body, fatal=False)
        if content is None:
            body.ClearField("viewerMode")
            content = self.post(self.VIEWER_PATH, body, fatal=False)
        if content is not None:
            index = fuz_pb2.MagazineViewer2Response()
            try:
                index.ParseFromString(content)
            except DecodeError:
                index = None
            if index is not None and index.pages and index.magazineIssue.magazineIssueId:
                return index

        print(f"[bold red]无法获取{magazine_issue_id}的内容，可能该期已下架或无法阅读")
        return None

    def check_and_update(self):
        store_issues = self.get_store_index()
        if not store_issues:
            print(f"[bold red]商店中没有找到包含「{self.MAGAZINE_FILTER}」的杂志，请检查 MAGAZINE_FILTER 设置")
            return

        print(f"[bold blue]共追踪{len(store_issues)}本杂志，下载历史中已有{len(self.history)}期")
        for entry in store_issues:
            try:
                self.check_magazine(entry)
            except Exception as e:
                print(f"[bold red]检查{entry['name']}时出错: {e}")
        print("[bold green]更新检查完毕")

    def check_magazine(self, entry: dict):
        """补全从已下载的最旧一期到最新一期之间漏掉的期号"""
        magazine_raw = entry['name']
        magazine_dir = self.get_magazine_name(magazine_raw)
        latest_id = entry['id']

        issues = self.get_magazine_issues(latest_id)
        if not issues:
            issues = [{'id': latest_id, 'issue': entry['issue'], 'date': entry['date'], 'name': magazine_raw}]
        issues = {issue['id']: issue for issue in issues}
        issues.setdefault(latest_id, {'id': latest_id, 'issue': entry['issue'], 'date': entry['date'],
                                      'name': magazine_raw})
        issues = list(issues.values())

        known = self.known_issue_ids(magazine_dir, magazine_raw, issues)
        if not known:
            pending = [issue for issue in issues if issue['id'] == latest_id]
        else:
            oldest = min(known)
            pending = [issue for issue in issues if issue['id'] not in known and issue['id'] > oldest]

        if not pending:
            print(f"[bold green]{magazine_raw}: 已是最新({entry['issue']})")
            return

        pending.sort(key=lambda issue: issue['id'])
        missing = [issue for issue in pending if issue['id'] != latest_id]
        if missing:
            print(f"[bold blue]{magazine_raw}: 检测到{len(missing)}期漏下的期号，将一并补全")
        print(f"[bold blue]{magazine_raw}: 开始下载 " + '、'.join(issue['issue'] for issue in pending))

        for index, issue in enumerate(pending):
            try:
                self.download_issue(issue['id'])
            except Exception as e:
                print(f"[bold red]下载{issue['issue']}失败: {e}")
            if index < len(pending) - 1:
                self.random_wait()

    def known_issue_ids(self, magazine_dir: str, magazine_raw: str, issues: list) -> set:
        """已拥有的期号：下载历史 + 磁盘上实际存在的文件"""
        known = set()
        for issue_id, record in self.history.items():
            if record.get('magazine_dir') == magazine_dir or record.get('magazine') == magazine_raw:
                known.add(int(issue_id))
        for issue in issues:
            if issue['id'] not in known and self.issue_exists_on_disk(magazine_dir, issue['issue']):
                known.add(issue['id'])
        return known

    def issue_exists_on_disk(self, magazine_dir: str, issue_name: str) -> bool:
        if not issue_name:
            return False
        base = os.path.join(self.output_dir, magazine_dir, f"[{magazine_dir}]{self.has_numbers(issue_name)}")
        return os.path.exists(base + ".cbz") or os.path.isdir(base)

    def download_magazines(self):
        magazine_ids = [int(item) for item in str(self.magazine).split(',') if item.strip()]
        for index, magazine_id in enumerate(magazine_ids):
            self.download_issue(magazine_id)
            if index < len(magazine_ids) - 1:
                self.random_wait()
        print("[bold green]所有任务已全部运行完成!")

    def download_issue(self, magazine_issue_id: int) -> bool:
        index = self.get_magazine_index(int(magazine_issue_id))
        if index is None:
            return False

        magazine_raw = str(index.magazineIssue.magazineName)
        magazine_dir = self.get_magazine_name(magazine_raw)
        issue_name = str(index.magazineIssue.magazineIssueName)
        title = f"[{magazine_dir}]{self.has_numbers(issue_name)}"
        folder = f"{magazine_dir}/{title}"
        save_dir = os.path.join(self.output_dir, magazine_dir, title)

        total, done = self.download_pages(save_dir, index, title)
        if total == 0:
            print("[bold yellow]本期没有获取到任何可下载的图片，将不记录到下载历史")
            return False
        if done < total:
            print(f"[bold yellow]本期有{total - done}张图片没有下载成功，将不记录到下载历史，请重新运行命令")
            return False

        self.record_download(int(magazine_issue_id), magazine_raw, magazine_dir, issue_name,
                             str(index.magazineIssue.updatedDate))
        print(f"[bold green]{escape(title)}下载完成！如果下载时遇见报错，请重新运行一下命令即可")
        if self.compress:
            self.compress_folder(folder, title, magazine_raw)
        return True

    def download_pages(self, save_dir: str, index, title: str):
        os.makedirs(save_dir, exist_ok=True)
        pages = [(position, page.image) for position, page in enumerate(index.pages) if page.image.imageUrl]
        done = 0

        progress = Progress(TextColumn("[bold yellow]正在下载 {task.description}"),
                            BarColumn(), TaskProgressColumn())
        with progress:
            task = progress.add_task(escape(title), total=len(pages))
            with ThreadPoolExecutor(max_workers=self.threads) as pool:
                futures = [pool.submit(self.download_page, save_dir, position, image)
                           for position, image in pages]
                for future in as_completed(futures):
                    if future.result():
                        done += 1
                    progress.advance(task)
        return len(pages), done

    def download_page(self, save_dir: str, position: int, image) -> bool:
        """下载并解密单页，文件名按页序号编号以保证 cbz 内顺序连续"""
        url = image.imageUrl
        path = url.split("?", 1)[0]
        encrypted = path.endswith(".enc")
        if encrypted:
            path = path[:-4]
        extension = path.rsplit(".", 1)[-1].lower()
        if not (extension.isascii() and extension.isalnum()):
            extension = "jpg"

        target = os.path.join(save_dir, f"{position:03d}.{extension}")
        if os.path.exists(target):
            return True

        response = self.request("GET", self.IMG_HOST + url, fatal=False)
        if response is None:
            return False

        data = response.content
        try:
            if encrypted:
                decryptor = Cipher(algorithms.AES(bytes.fromhex(image.encryptionKey)),
                                   modes.CBC(bytes.fromhex(image.iv))).decryptor()
                data = decryptor.update(data) + decryptor.finalize()
            with open(target, "wb") as f:
                f.write(data)
        except (ValueError, OSError) as e:
            print(f"[bold red]保存{target}失败: {e}")
            return False
        return True

    def compress_folder(self, folder: str, title: str, series: str):
        print("[bold yellow]正在进行压缩中...")
        with console.status(f"[bold yellow]正在将{escape(title)}压缩成cbz中"):
            target = package_cbz(self.output_dir, folder, title, series)
        shutil.rmtree(os.path.join(self.output_dir, folder), ignore_errors=True)
        print(f"[bold green]已经将图片打包压缩到{target}")

    @staticmethod
    def random_wait():
        random_time = random.randint(10, 20)
        print(f"[bold blue]等待{random_time}s后继续")
        time.sleep(random_time)


    def record_download(self, issue_id: int, magazine_raw: str, magazine_dir: str,
                        issue_name: str, release_date: str):
        self.history[int(issue_id)] = {
            'id': int(issue_id),
            'magazine': magazine_raw,
            'magazine_dir': magazine_dir,
            'issue': issue_name,
            'release_date': release_date,
            'downloaded_at': datetime.now().isoformat(timespec='seconds'),
        }
        self.save_history()

    def load_history(self) -> dict:
        if not os.path.exists(self.history_file):
            return {}
        try:
            with open(self.history_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            print(f"[bold yellow]读取下载历史失败，将重新建立: {e}")
            return {}

        if isinstance(data, list):
            print("[bold yellow]检测到旧版下载历史，正在转换为新版格式...")
            history = {}
            for item in data:
                try:
                    issue_id = int(item['id'])
                except (KeyError, TypeError, ValueError):
                    continue
                magazine_raw = str(item.get('name', ''))
                history[issue_id] = {
                    'id': issue_id,
                    'magazine': magazine_raw,
                    'magazine_dir': self.get_magazine_name(magazine_raw),
                    'issue': '',
                    'release_date': str(item.get('date', '')),
                    'downloaded_at': '',
                    'migrated': True,
                }
            print(f"[bold green]已从旧版历史中转换{len(history)}条记录")
            return history

        history = {}
        for key, value in (data.get('downloaded') or {}).items():
            try:
                history[int(key)] = value
            except (TypeError, ValueError):
                continue
        return history

    def save_history(self):
        payload = {
            'version': self.HISTORY_VERSION,
            'downloaded': {str(issue_id): record for issue_id, record in sorted(self.history.items())},
        }
        tmp_file = self.history_file + ".tmp"
        try:
            with open(tmp_file, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=4)
            os.replace(tmp_file, self.history_file)
        except OSError as e:
            print(f"[bold red]保存下载历史失败: {e}")


    @staticmethod
    def get_magazine_name(magazine_name: str) -> str:
        return ComicFuzExtractor.MAGAZINE_DIRS.get(magazine_name, magazine_name)

    @staticmethod
    def has_numbers(text: str) -> str:
        return "".join(str(int(i)) if i.isdigit() else i for i in text)


def env_flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("true", "1", "t", "yes", "y")


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description="ComicFuz 杂志下载器（Mini Ver）")
    parser.add_argument("--magazine", help="要下载的期号ID，多个用逗号分隔")
    args = parser.parse_args()

    output_dir = os.getenv("OUTPUT_DIR")
    if not output_dir:
        raise SystemExit("请在 .env 或环境变量中设置 OUTPUT_DIR")

    threads = os.getenv("THREADS") or ""
    ComicFuzExtractor(
        output_dir=output_dir,
        user_email=os.getenv("USER_EMAIL"),
        password=os.getenv("PASSWORD"),
        token_file=os.getenv("TOKEN_FILE"),
        proxy=os.getenv("PROXY"),
        magazine=args.magazine,
        compress=env_flag("COMPRESS"),
        check_update=env_flag("CHECK_UPDATE"),
        threads=int(threads) if threads.isdigit() else 4,
    ).run()


if __name__ == "__main__":
    main()
