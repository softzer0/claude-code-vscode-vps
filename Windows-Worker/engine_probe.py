"""One bounded Docker Desktop read, launched as an isolated Python child."""
import http.client
import io
import json

ENDPOINT = 'npipe:////./pipe/dockerDesktopLinuxEngine'


class Pipe:
    def __init__(self, raw):
        self.raw = raw

    def makefile(self, mode):
        return io.BufferedReader(self.raw)


def read_info():
    # A fixed local target only. Never accept a pipe name, URL or request from a job.
    with open(r'\\.\pipe\dockerDesktopLinuxEngine', 'r+b', buffering=0) as pipe:
        pipe.write(b'GET /info HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n')
        with http.client.HTTPResponse(Pipe(pipe)) as response:
            response.begin()
            if response.status != 200:
                raise ValueError('Docker Desktop health request failed')
            data = json.loads(response.read(1024 * 1024))
    return [data['Name'], data['OSType'], data['NCPU']]


if __name__ == '__main__':
    print(json.dumps(read_info()))
