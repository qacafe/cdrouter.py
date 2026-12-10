#
# Copyright (c) 2022-2023 by QA Cafe.
# All Rights Reserved.
#

from collections import namedtuple
from os import environ
from os.path import basename
import re
import tarfile
from time import sleep, time
from urllib.parse import urlparse

import docker
import pytest

from cdrouter import CDRouter

CDRouterVersion = namedtuple('CDRouterVersion', ['major', 'minor', 'build'], defaults=[0, 0])

_cdrouter_version = None
def cdrouter_version():
    global _cdrouter_version    # pylint: disable=global-statement
    if _cdrouter_version is not None:
        return _cdrouter_version
    client = docker.from_env()
    if 'CDR_DOCKER_PULL' not in environ or environ.get('CDR_DOCKER_PULL') != '0':
        client.images.pull(environ.get('CDR_DOCKER_IMAGE'))
    container = client.containers.create(
        environ.get('CDR_DOCKER_IMAGE'),
        ['-c', '/usr/cdrouter/bin/cdrouter -version'],
        entrypoint=['/bin/bash'])
    container.start()
    container.wait()
    ver = container.logs()
    container.remove()
    m = re.search(r'Version (\d+)\.(\d+) build (\d+)', str(ver))
    if m is None:
        raise ValueError('unable to parse cdrouter version: {}'.format(ver))
    major, minor, build = int(m.group(1)), int(m.group(2)), int(m.group(3))
    _cdrouter_version = CDRouterVersion(major, minor, build)
    return _cdrouter_version

def cdrouter_diagnostics(container):
    """Collect CDRouter's own startup errors from a running container."""
    cmds = [
        ('cdrouter.log errors', 'grep -i error /usr/cdrouter-data/logs/cdrouter.log | tail -n 20'),
        ('cdrouter-cli -check-license', '/usr/cdrouter/bin/cdrouter-cli -check-license 2>&1 | tail -n 20'),
    ]
    out = []
    for (title, cmd) in cmds:
        try:
            (_, output) = container.exec_run(['/bin/sh', '-c', cmd])
            out.append('--- {} ---\n{}'.format(title, output.decode(errors='replace').rstrip()))
        except Exception as e: # pylint: disable=broad-except
            out.append('--- {} ---\n(failed: {!r})'.format(title, e))
    return '\n'.join(out)

@pytest.fixture(name="cdrouter")
def my_cdrouter():
    client = docker.from_env()

    if 'CDR_DOCKER_PULL' not in environ or environ.get('CDR_DOCKER_PULL') != '0':
        client.images.pull(environ.get('CDR_DOCKER_IMAGE'))

    container_environment = None
    container_volumes = None

    if 'CDR_DOCKER_LICENSE' in environ:
        container_environment = {'CDR_DOCKER_LICENSE': environ.get('CDR_DOCKER_LICENSE')}
    if 'CDR_DOCKER_VOLUMES' in environ:
        container_volumes = environ.get('CDR_DOCKER_VOLUMES').split(',')

    container = client.containers.create(
        environ.get('CDR_DOCKER_IMAGE'),
        auto_remove=True, tty=True, privileged=True,
        publish_all_ports=True,
        environment=container_environment,
        volumes=container_volumes)
    container.start()

    try:
        info = client.api.inspect_container(container.id)

        # Published ports are on the Docker host: DOCKER_HOST's host if remote (CI DinD), else the bridge gateway
        ip = urlparse(environ.get('DOCKER_HOST', '')).hostname or info['NetworkSettings']['Gateway']
        port = info['NetworkSettings']['Ports']['80/tcp'][0]['HostPort']
        base = 'http://{}:{}'.format(ip, port)
        c = CDRouter(base)
        port_https = info['NetworkSettings']['Ports']['443/tcp'][0]['HostPort']
        base_https = 'https://{}:{}'.format(ip, port_https)
        c_https = CDRouter(base_https, insecure=True)

        ok = False
        exit_code = 3
        timeout = time() + 30
        while ok is False and time() < timeout:
            (exit_code, _) = container.exec_run(['/usr/cdrouter/etc/cdrouter.sh', 'status'])
            if exit_code == 0:
                ok = True
                break
            sleep(0.5)
        if ok is False:
            raise ValueError('unable to start cdrouter')

        ok = False
        last_err = None
        timeout = time() + 60
        while ok is False and time() < timeout:
            try:
                c.system.time()
                ok = True
                break
            except Exception as e: # pylint: disable=broad-except
                last_err = e
                sleep(0.5)
        if ok is False:
            raise ValueError('unable to connect to cdrouter at {}: {!r}\n{}'.format(
                base, last_err, cdrouter_diagnostics(container)))
    except:
        container.stop(timeout=0)
        raise

    yield {
        'container':  container,
        'ip':         ip,
        'port':       port,
        'base':       base,
        'c':          c,
        'port_https': port_https,
        'base_https': base_https,
        'c_https':    c_https
    }

    container.stop(timeout=0)

@pytest.fixture(name="c")
def my_c(cdrouter):
    yield cdrouter['c']

@pytest.fixture(name="c_https")
def my_c_https(cdrouter):
    yield cdrouter['c_https']

def import_all_from_file(c, path, replace_existing=True):
    with open(path, 'rb') as fd: # pylint: disable=unspecified-encoding
        imp = c.imports.stage_import_from_file(fd)
    impreq = c.imports.get_commit_request(imp.id)
    impreq = should_import_all(impreq, replace_existing=replace_existing)
    return c.imports.commit(imp.id, impreq)

def should_import_all(impreq, replace_existing=True):
    impreq.replace_existing = replace_existing
    for x in impreq.configs:
        impreq.configs[x].should_import = True
    for x in impreq.devices:
        impreq.devices[x].should_import = True
    for x in impreq.packages:
        impreq.packages[x].should_import = True
    for x in impreq.results:
        impreq.results[x].should_import = True
    return impreq

@pytest.fixture(name="copy_file_from_container")
def my_copy_file_from_container(tmp_path):
    tmp_path = str(tmp_path)

    def _my_copy_file_from_container(container, path):
        (exit_code, output) = container.exec_run(['/bin/sh', '-c', 'ls {} | head -n1'.format(path)])
        assert exit_code == 0
        lspath = output.decode().strip()
        base = basename(lspath)

        bits, _ = container.get_archive(lspath)

        local_path = '{}/{}'.format(tmp_path, 'files.tar')
        with open(local_path, 'wb') as fd: # pylint: disable=unspecified-encoding
            for chunk in bits:
                fd.write(chunk)

        with tarfile.open(local_path, mode='r') as tar:
            tar.extractall(path=tmp_path)

        return '{}/{}'.format(tmp_path, base)
    return _my_copy_file_from_container

@pytest.fixture(name="copy_file_to_container")
def my_copy_file_to_container(tmp_path):
    tmp_path = str(tmp_path)

    def _my_copy_file_to_container(container, path):
        tarpath = '{}/{}'.format(tmp_path, 'files.tar')

        with tarfile.open(tarpath, 'w') as tar:
            tar.add(path, arcname=basename(path))

        dstpath = '/tmp'

        with open(tarpath, 'rb') as fd: # pylint: disable=unspecified-encoding
            container.put_archive(dstpath, fd)

        return '{}/{}'.format(dstpath, basename(path))

    return _my_copy_file_to_container
