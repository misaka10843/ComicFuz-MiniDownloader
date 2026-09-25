import json
import os
import random
import re
import shutil
import time
from datetime import datetime
from queue import Queue
from threading import Thread

import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from google.protobuf import json_format
from google.protobuf.message import DecodeError
from requests import RequestException
from rich import print
from rich.console import Console
from rich.progress import track

import fuz_pb2
from cp_cbz import package_cbz

console = Console()

# 下载历史的格式版本
HISTORY_VERSION = 2


class ComicFuzExtractor:
    COOKIE = "is_logged_in=true; fuz_session_key="
    USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 "
                  "Safari/537.36 Edg/126.0.0.0")

    API_HOST = "https://api.comic-fuz.com"
    IMG_HOST = "https://img.comic-fuz.com"
    TABLE = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_"
    T_MAP = {s: i for i, s in enumerate(TABLE)}

    # 需要追踪的杂志名关键字(商店中杂志名包含该关键字的都会被追踪)
    MAGAZINE_FILTER = "まんがタイムきらら"
    # 下载历史文件,记录每一期是否已经下载
    HISTORY_FILE = "store_data.json"

    def __init__(self,
                 output_dir: str,
                 user_email: str,
                 password: str,
                 token_file: str,
                 proxy: str,
                 magazine: str,
                 compress: bool = False,
                 check_update: bool = False,
                 history_file: str = None):
        self.output_dir = output_dir
        self.user_email = user_email
        self.password = password
        self.token_file = token_file
        self.proxy = {'http': f'http://{proxy}', 'https': f'http://{proxy}'} if proxy else {}
        self.magazine = magazine
        self.compress = compress
        self.check_update = check_update
        self.history_file = history_file or self.HISTORY_FILE

        os.makedirs(self.output_dir, exist_ok=True)
        # {期号id: {id, magazine, magazine_dir, issue, release_date, downloaded_at}}
        self.history = self.load_history()
        self.token = self.get_session()

    def run(self):
        try:
            if self.check_update:
                self.check_and_update()
            elif self.magazine:
                self.download_magazines()
            else:
                print("[bold red]您并没有填写杂志ID并没有开启更新模式")
                exit(1)
        finally:
            self.save_history()

    def get_session(self) -> str:
        if self.token_file and os.path.exists(self.token_file):
            with open(self.token_file) as f:
                token = f.read().strip()
            if self.check_sign(token):
                return token
        return self.sign()

    def sign(self) -> str:
        body = fuz_pb2.SignInRequest()
        body.deviceInfo.deviceType = fuz_pb2.DeviceInfo.DeviceType.BROWSER
        body.email = self.user_email
        body.password = self.password
        url = self.API_HOST + "/v1/sign_in"
        response = self.request_with_retries("POST", url, data=body.SerializeToString())
        res = fuz_pb2.SignInResponse()
        res.ParseFromString(response.content)
        if not res.success:
            print("[bold red]登录失败,请检查您的账号密码是否准确无误")
            exit(1)
        token = None
        for header in response.headers:
            m = re.match(r'fuz_session_key=(\w+)(;.*)?', response.headers[header])
            if m:
                token = m.group(1)
                break
        if token and self.token_file:
            with open(self.token_file, "w") as f:
                f.write(token)
            print(f"[bold green]您的token已经存放到{self.token_file}中,请妥善保管")
        return token

    def check_sign(self, token: str) -> bool:
        url = self.API_HOST + "/v1/web_mypage"
        headers = {
            "user-agent": self.USER_AGENT,
            "cookie": self.COOKIE + token
        }
        response = self.request_with_retries("POST", url, headers=headers)
        res = fuz_pb2.WebMypageResponse()
        res.ParseFromString(response.content)
        if res.mailAddress:
            print(f"[#FFB6C1]Login as: {res.mailAddress}")
            return True
        return False

    def get_store_index(self):
        """获取商店中各本被追踪杂志的最新一期"""
        body = fuz_pb2.BookStorePageRequest()
        body.deviceInfo.deviceType = fuz_pb2.DeviceInfo.DeviceType.BROWSER
        res = self.get_index("/v1/store_3", body.SerializeToString())
        index = fuz_pb2.BookStorePage()
        index.ParseFromString(res)

        latest = {}
        for section in index.info.nested_message3:
            for detail in section.details:
                if self.MAGAZINE_FILTER not in str(detail.magazineName):
                    continue
                name = str(detail.magazineName)
                item = {
                    'id': int(detail.id),
                    'date': str(detail.updateDate1[:-3]),
                    'issue': str(detail.date),
                    'name': name
                }
                # 同一本杂志可能出现多次,只保留最新的一期
                if name not in latest or item['id'] > latest[name]['id']:
                    latest[name] = item
        return [latest[name] for name in sorted(latest)]

    def get_magazine_issues(self, magazine_issue_id: int):
        """获取指定期号所属杂志的近期期号列表(含最新一期)

        商店只会给出每本杂志的最新一期,漏掉的期号只能从这里补回来。
        """
        body = fuz_pb2.MagazineIssueDetailRequest()
        body.deviceInfo.deviceType = fuz_pb2.DeviceInfo.DeviceType.BROWSER
        body.magazineIssueId = magazine_issue_id
        # 拿不到期号列表不应该让整次更新检查失败,退回只检查最新一期即可
        try:
            res = self.get_index("/v1/magazine_issue_detail", body.SerializeToString(), fatal=False)
        except Exception as e:
            print(f"[bold yellow]获取杂志期号列表失败,将只检查最新一期: {e}")
            return []
        if not res:
            print("[bold yellow]获取杂志期号列表失败,将只检查最新一期")
            return []

        detail = fuz_pb2.MagazineIssueDetailResponse()
        try:
            detail.ParseFromString(res)
        except DecodeError:
            print("[bold yellow]无法解析杂志期号列表,将只检查最新一期")
            return []

        issues = []
        for issue in detail.issues:
            issues.append({
                'id': int(issue.magazineIssueId),
                'issue': str(issue.magazineIssueName),
                'date': str(issue.updatedDate),
                'name': str(issue.magazineName) or str(detail.magazineName)
            })
        return issues

    def check_and_update(self):
        store_issues = self.get_store_index()
        if not store_issues:
            print(f"[bold red]商店中没有找到包含「{self.MAGAZINE_FILTER}」的杂志,请检查MAGAZINE_FILTER设置")
            return

        print(f"[bold blue]共追踪{len(store_issues)}本杂志,下载历史中已有{len(self.history)}期")

        for entry in store_issues:
            try:
                self.check_magazine(entry)
            except Exception as e:
                print(f"[bold red]检查{entry['name']}时出错: {e}")

        print("[bold green]更新检查完毕")

    def check_magazine(self, entry: dict):
        """检查一本杂志: 补全从已下载的最旧一期到最新一期之间所有漏掉的期号"""
        magazine_raw = entry['name']
        magazine_dir = self.get_magazine_name(magazine_raw)
        latest_id = entry['id']

        issues = self.get_magazine_issues(latest_id)
        if not issues:
            issues = [{'id': latest_id, 'issue': entry['issue'], 'date': entry['date'], 'name': magazine_raw}]
        # 去重,并确保最新一期一定在列表里
        issues = {issue['id']: issue for issue in issues}
        issues.setdefault(latest_id, {'id': latest_id, 'issue': entry['issue'], 'date': entry['date'],
                                      'name': magazine_raw})
        issues = list(issues.values())

        known = self.known_issue_ids(magazine_dir, magazine_raw, issues)
        if not known:
            # 第一次追踪这本杂志时只下载最新一期,避免一口气下载整段历史
            pending = [issue for issue in issues if issue['id'] == latest_id]
        else:
            # 只补全不比已下载的最旧一期更老的期号
            oldest = min(known)
            pending = [issue for issue in issues if issue['id'] not in known and issue['id'] > oldest]

        if not pending:
            print(f"[bold green]{magazine_raw}: 已是最新({entry['issue']})")
            return

        pending.sort(key=lambda issue: issue['id'])
        missing = [issue for issue in pending if issue['id'] != latest_id]
        if missing:
            print(f"[bold blue]{magazine_raw}: 检测到{len(missing)}期漏下的期号,将一并补全")
        print(f"[bold blue]{magazine_raw}: 开始下载 " + '、'.join(issue['issue'] for issue in pending))

        for index, issue in enumerate(pending):
            try:
                self.download_issue(issue['id'])
            except Exception as e:
                # 单独一期出错不影响其余期号的补全,下次运行还会重试这一期
                print(f"[bold red]下载{issue['issue']}失败: {e}")
            if index < len(pending) - 1:
                self.random_wait()

    def known_issue_ids(self, magazine_dir: str, magazine_raw: str, issues: list) -> set:
        """已经拥有(已下载)的期号id: 下载历史 + 磁盘上实际存在的文件"""
        known = set()
        for issue_id, record in self.history.items():
            if record.get('magazine_dir') == magazine_dir or record.get('magazine') == magazine_raw:
                known.add(int(issue_id))

        for issue in issues:
            if issue['id'] in known:
                continue
            if self.issue_exists_on_disk(magazine_dir, issue['issue']):
                known.add(issue['id'])
        return known

    def issue_exists_on_disk(self, magazine_dir: str, issue_name: str) -> bool:
        """判断某一期是否已经存在于下载目录(压缩包或未压缩的文件夹)"""
        if not issue_name:
            return False
        base = os.path.join(self.output_dir, magazine_dir,
                            f"[{magazine_dir}]{self.has_numbers(issue_name)}")
        return os.path.exists(base + ".cbz") or os.path.isdir(base)

    def download_magazines(self):
        magazine_ids = [int(item) for item in str(self.magazine).split(',') if item.strip()]
        for index, magazine_id in enumerate(magazine_ids):
            self.download_issue(magazine_id)
            if index < len(magazine_ids) - 1:
                self.random_wait()
        print(f"[bold green]所有任务已全部运行完成!")

    def download_issue(self, magazine_id: int) -> bool:
        """下载单独一期,成功返回True"""
        que = Queue(4)
        Thread(target=self.worker, args=(que,), daemon=True).start()
        downloaded_info = self.down_magazine(int(magazine_id), que)
        if not downloaded_info:
            return False
        if self.compress:
            print(downloaded_info)
            self.compression(downloaded_info[0], downloaded_info[1], downloaded_info[2])
        return True

    @staticmethod
    def random_wait():
        random_time = random.randint(10, 20)
        print(f"[bold blue]等待{random_time}s后继续")
        time.sleep(random_time)

    def get_index(self, path: str, body: str, fatal: bool = True):
        url = self.API_HOST + path
        headers = {"user-agent": self.USER_AGENT}
        if self.token:
            headers["cookie"] = self.COOKIE + self.token

        response = self.request_with_retries("POST", url, data=body, headers=headers, fatal=fatal)
        if response is None:
            return None

        if response.status_code != 200:
            if not fatal:
                return None
            raise Exception("获取相关信息出错！请检查ID参数是否正确！或者稍后重试")

        return response.content

    def get_magazine_index(self, magazine_id: int):
        body = fuz_pb2.MagazineViewer2Request()
        body.deviceInfo.deviceType = fuz_pb2.DeviceInfo.DeviceType.BROWSER
        body.magazineIssueId = magazine_id
        body.viewerMode.imageQuality = fuz_pb2.ViewerMode.ImageQuality.HIGH

        res = self.get_index("/v1/magazine_viewer_2", body.SerializeToString())
        index = fuz_pb2.MagazineViewer2Response()
        try:
            index.ParseFromString(res)
        except DecodeError:
            print(f"[bold red]无法获取{magazine_id}的内容,可能该期已下架或无法阅读")
            return None
        if not index.magazineIssue.magazineIssueId or not index.pages:
            print(f"[bold red]无法获取{magazine_id}的内容,可能该期已下架或无法阅读")
            return None
        return index

    def down_magazine(self, magazine_id, que):
        magazine = self.get_magazine_index(magazine_id)
        if magazine is None:
            return None
        magazine_raw = str(magazine.magazineIssue.magazineName)
        magazine_name = self.get_magazine_name(magazine_raw)
        issue_name = str(magazine.magazineIssue.magazineIssueName)
        folder_name = f"{magazine_name}/[{magazine_name}]{self.has_numbers(issue_name)}"
        expected, actual = self.down_pages(
            f"{self.output_dir}/{folder_name}/",
            magazine, que,
            f"[{magazine_name}]{issue_name}[/]")

        # 没下全就不记录历史、也不压缩,下次运行时会自动重试
        if expected == 0:
            print("[bold yellow]本期没有获取到任何可下载的图片,将不记录到下载历史")
            return None
        if actual < expected:
            print(f"[bold yellow]本期有{expected - actual}张图片没有下载成功,将不记录到下载历史,请重新运行命令")
            return None

        self.record_download(int(magazine_id), magazine_raw, magazine_name, issue_name,
                             str(magazine.magazineIssue.updatedDate))
        print(
            f"[bold green]{self.has_numbers(issue_name)}下载完成！如果下载时遇见报错,请重新运行一下命令即可")
        return folder_name, magazine_name, self.has_numbers(issue_name)

    def down_pages(self, save_dir: str, data, que: Queue, book_name: str):
        os.makedirs(save_dir, exist_ok=True)
        with open(save_dir + "index.protobuf", "wb") as f:
            f.write(data.SerializeToString())
        with open(save_dir + "index.json", "w", encoding='utf-8') as f:
            json.dump(json_format.MessageToDict(data),
                      f, ensure_ascii=False, indent=4)

        expected = 0
        for page in data.pages:
            if page.image.imageUrl and re.match(r'.*/([0-9a-zA-Z_-]+)\.(\w+)\.enc\?.*', page.image.imageUrl):
                expected += 1

        for page in track(data.pages, description=f"[bold yellow]正在下载:{book_name}[/]"):
            t = Thread(target=self.download, name=page.image.imageUrl,
                       args=(save_dir, page.image))
            t.start()
            que.put(t)
        que.join()

        actual = len([name for name in os.listdir(save_dir) if not name.startswith('index.')])
        return expected, actual

    def download(self, save_dir: str, image: fuz_pb2.ViewerPage.Image, overwrite=False):
        if not image.imageUrl:
            print(f"[blue]无法获取图片链接,返回内容如下: {image}")
            return
        name = re.match(r'.*/([0-9a-zA-Z_-]+)\.(\w+)\.enc\?.*', image.imageUrl)
        if not name or not name.group(1):
            print(f"[blue]无法检测文件名,返回内容如下: {image}")
            return
        name_num = "%03d" % self.b64_to_10(name.group(1))
        name = f"{save_dir}{name_num}.{name.group(2)}"
        if not overwrite and os.path.exists(name):
            print(f"图片已有,将跳过此图片,返回内容如下: {name}")
            return
        data = self.request_with_retries("GET", self.IMG_HOST + image.imageUrl).content
        key = bytes.fromhex(image.encryptionKey)
        iv = bytes.fromhex(image.iv)
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        out = decryptor.update(data) + decryptor.finalize()
        with open(name, "wb") as f:
            f.write(out)

    def compression(self, download_dir: str, magazine_name: str, magazine_issue_name: str):
        print("[bold yellow]正在进行压缩中...")
        with console.status(f"[bold yellow]正在将{download_dir}压缩成cbz中"):
            try:
                package_cbz(f'[{magazine_name}]{magazine_issue_name}', self.output_dir, download_dir, magazine_name)
            finally:
                shutil.rmtree(f'{self.output_dir}/{download_dir}')
        print(
            f"[bold green]已经将图片打包压缩到{self.output_dir}/{magazine_name}/[{magazine_name}]{magazine_issue_name}.cbz")

    @staticmethod
    def worker(que):
        while True:
            item = que.get()
            item.join()
            que.task_done()

    @staticmethod
    def b64_to_10(s: str) -> int:
        i = 0
        for c in s:
            i = i * 64 + ComicFuzExtractor.T_MAP[c]
        return i

    @staticmethod
    def get_magazine_name(magazine_name):
        names = {
            'まんがタイムきらら': "MangaTimeKirara",
            'まんがタイムきららMAX': "MangaTimeKiraraMax",
            'まんがタイムきららキャラット': "MangaTimeKiraraCarat",
            'まんがタイムきららフォワード': "MangaTimeKiraraForward"
        }
        return names.get(magazine_name, magazine_name)

    @staticmethod
    def has_numbers(chat):
        return "".join(str(int(i)) if i.isdigit() else i for i in chat)

    @staticmethod
    def request_with_retries(method, url, fatal: bool = True, **kwargs):
        max_retries = 3
        for attempt in range(max_retries):
            try:
                response = requests.request(method, url, **kwargs)
                response.raise_for_status()  # 针对HTTP错误引发异常
                return response
            except RequestException as e:
                print(f"尝试第 {attempt + 1} 次失败: {e}")
                if attempt + 1 == max_retries:
                    if fatal:
                        print("所有重试尝试均已失败。正在退出程序。")
                        exit(1)
                    raise
                time.sleep(2)  # 在下一次重试前等待2秒
        return None

    def record_download(self, issue_id: int, magazine_raw: str, magazine_dir: str,
                        issue_name: str, release_date: str):
        """把下载成功的一期记录到下载历史"""
        self.history[int(issue_id)] = {
            'id': int(issue_id),
            'magazine': magazine_raw,
            'magazine_dir': magazine_dir,
            'issue': issue_name,
            'release_date': release_date,
            'downloaded_at': datetime.now().isoformat(timespec='seconds')
        }
        self.save_history()

    def load_history(self) -> dict:
        """读取下载历史,并兼容旧版本只记录最新一期的格式"""
        if not os.path.exists(self.history_file):
            return {}
        try:
            with open(self.history_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            print(f"[bold yellow]读取下载历史失败,将重新建立: {e}")
            return {}

        # 旧版本格式: [{'id': ..., 'date': ..., 'name': ...}, ...]
        if isinstance(data, list):
            print("[bold yellow]检测到旧版下载历史,正在转换为新版格式...")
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
                    'migrated': True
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
            'version': HISTORY_VERSION,
            'downloaded': {str(issue_id): record for issue_id, record in sorted(self.history.items())}
        }
        tmp_file = self.history_file + ".tmp"
        try:
            with open(tmp_file, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=4)
            os.replace(tmp_file, self.history_file)
        except OSError as e:
            print(f"[bold red]保存下载历史失败: {e}")


if __name__ == "__main__":
    import argparse
    from dotenv import load_dotenv

    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--magazine", type=str, required=False, help="Magazine number to download")
    args = parser.parse_args()

    # 从环境变量中获取参数
    output_dir = os.getenv("OUTPUT_DIR")
    user_email = os.getenv("USER_EMAIL")
    password = os.getenv("PASSWORD")
    token_file = os.getenv("TOKEN_FILE")
    proxy = os.getenv("PROXY")
    compress = os.getenv("COMPRESS", "False").lower() in ("true", "1", "t")
    check_update = os.getenv("CHECK_UPDATE", "False").lower() in ("true", "1", "t")

    # 创建实例并运行
    extractor = ComicFuzExtractor(output_dir, user_email, password, token_file, proxy, args.magazine, compress,
                                  check_update)
    extractor.run()
