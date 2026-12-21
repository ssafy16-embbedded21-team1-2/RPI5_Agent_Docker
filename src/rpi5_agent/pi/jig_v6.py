#!/usr/bin/env python3
"""GPIO 지그 v6 나안. Pi에서만 실행. 조립 0~7, 전체 all, 검증 뒤 diag."""
import argparse
import os
import re
import signal
import subprocess
import sys
import time
from collections import defaultdict

MUX = ['L1', 'L2', 'R1', 'R2']
CHANNEL = {'L1': {4: 1, 5: 11, 6: 12, 9: 7, 10: 10, 11: 8, 13: 13, 17: 2, 19: 14, 22: 9, 26: 15, 27: 5}, 'L2': {4: 4, 5: 9, 6: 10, 9: 7, 10: 2, 11: 8, 13: 11, 17: 6, 19: 0, 22: 1, 26: 3, 27: 5}, 'R1': {7: 7, 8: 8, 12: 4, 14: 13, 15: 10, 16: 2, 18: 14, 20: 1, 21: 0, 23: 6, 24: 5, 25: 3}, 'R2': {7: 6, 8: 7, 12: 5, 14: 9, 15: 11, 16: 4, 18: 8, 20: 12, 21: 15, 23: 10, 24: 14, 25: 13}}
CTRL = {'L1': {'EN': 0, 'S0': 1, 'S1': 2, 'S2': 3, 'S3': 4}, 'L2': {'EN': 11, 'S0': 12, 'S1': 13, 'S2': 14, 'S3': 15}, 'R1': {'EN': 5, 'S0': 6, 'S1': 7, 'S2': 10, 'S3': 9}, 'R2': {'EN': 8, 'S0': 12, 'S1': 13, 'S2': 14, 'S3': 15}}
BRANCH = {'L1': {4: ['009', '010'], 5: ['004'], 6: ['005'], 9: ['002'], 10: ['022', '023'], 11: ['003'], 13: ['006'], 17: ['001'], 19: ['007'], 22: ['017', '018'], 26: ['008'], 27: ['013', '014']}, 'L2': {4: ['009', '011', '012'], 5: ['004', '034'], 6: ['005', '035'], 9: ['002', '032'], 10: ['022', '024', '025', '026'], 11: ['003', '033'], 13: ['006', '036'], 17: ['001', '031'], 19: ['007', '030'], 22: ['017', '019', '020', '021'], 26: ['027', '028', '029'], 27: ['013', '015', '016']}, 'R1': {7: ['039'], 8: ['038'], 12: ['040'], 14: ['044', '045'], 15: ['046', '047'], 16: ['041'], 18: ['037'], 20: ['042'], 21: ['043'], 23: ['050', '051'], 24: ['054', '055'], 25: ['059', '060']}, 'R2': {7: ['039', '071'], 8: ['038', '070'], 12: ['040', '072'], 14: ['068'], 15: ['046', '048', '049'], 16: ['041', '073'], 18: ['069'], 20: ['064', '065', '066'], 21: ['043', '067'], 23: ['050', '052', '053'], 24: ['054', '056', '057', '058'], 25: ['059', '061', '062', '063']}}
CONTROL_PATH = {'L1': {'EN': ['130'], 'S0': ['131'], 'S1': ['132'], 'S2': ['133'], 'S3': ['134']}, 'L2': {'EN': ['120'], 'S0': ['121'], 'S1': ['122'], 'S2': ['123'], 'S3': ['124']}, 'R1': {'EN': ['135'], 'S0': ['136'], 'S1': ['137'], 'S2': ['138'], 'S3': ['139']}, 'R2': {'EN': ['140'], 'S0': ['121', '141'], 'S1': ['122', '142'], 'S2': ['123', '143'], 'S3': ['124', '144']}}
MCP_LINES = ['074', '077', '125', '075', '076', '126', '128', '129']
SUPPLY = {'L1': ['074', '087', '075', '086'], 'L2': ['074', '077', '093', '075', '076', '092'], 'R1': ['074', '077', '078', '080', '082', '085', '099', '075', '076', '079', '081', '083', '084', '098'], 'R2': ['074', '077', '078', '080', '082', '105', '075', '076', '079', '081', '083', '104']}
BUS = {'L1': ['091', '110', '111', '112', '115'], 'L2': ['097', '113', '114', '115'], 'R1': ['103', '119'], 'R2': ['109', '116', '117', '118']}
PULL = {'L1': ['088', '089'], 'L2': ['094', '095'], 'R1': ['100', '101'], 'R2': ['106', '107']}
POWER1 = [['074', '077', '078', '080', '082', '085'], ['075', '076', '079', '081', '083', '084']]
TAP = {9: (11, '120', 't13'), 11: (12, '121', 't14'), 5: (13, '122', 't15'), 6: (14, '123', 't16'), 13: (15, '124', 't17')}
RECEIVER = 21
EN_MASK = 2337
LATCH = {'L1': [2337, 2339, 2341, 2343, 2345, 2347, 2349, 2351, 2353, 2355, 2357, 2359, 2361, 2363, 2365, 2367], 'L2': [2337, 6433, 10529, 14625, 18721, 22817, 26913, 31009, 35105, 39201, 43297, 47393, 51489, 55585, 59681, 63777], 'R1': [2337, 2401, 2465, 2529, 3361, 3425, 3489, 3553, 2849, 2913, 2977, 3041, 3873, 3937, 4001, 4065], 'R2': [2337, 6433, 10529, 14625, 18721, 22817, 26913, 31009, 35105, 39201, 43297, 47393, 51489, 55585, 59681, 63777]}
LINKS = {'001': ('T a6', 'L J8'), '002': ('T a11', 'L J13'), '003': ('T a12', 'L J14'), '004': ('T a15', 'L J17'), '005': ('T a16', 'L J18'), '006': ('T a17', 'L J19'), '007': ('T a18', 'L J20'), '008': ('T a19', 'L J21'), '009': ('T a4', 'L R-6'), '010': ('L R-7', 'L J7'), '011': ('L R-29', 'L R-35'), '012': ('L R-39', 'L J39'), '013': ('T a7', 'L R+9'), '014': ('L R+11', 'L J11'), '015': ('L R+29', 'L R+35'), '016': ('L R+40', 'L J40'), '017': ('T a8', 'T L+8'), '018': ('T L+13', 'L J15'), '019': ('T L+25', 'T a25'), '020': ('T e25', 'H e1'), '021': ('H a1', 'L J36'), '022': ('T a10', 'T L-10'), '023': ('T L-14', 'L J16'), '024': ('T L-26', 'T a26'), '025': ('T d26', 'H d2'), '026': ('H a2', 'L J37'), '027': ('T b19', 'T b27'), '028': ('T c27', 'H c3'), '029': ('H a3', 'L J38'), '030': ('L I20', 'L I35'), '031': ('L I8', 'L J41'), '032': ('L I13', 'L J42'), '033': ('L I14', 'L J43'), '034': ('L I17', 'L J44'), '035': ('L I18', 'L J45'), '036': ('L I19', 'L J46'), '037': ('T j6', 'R A8'), '038': ('T j12', 'R A14'), '039': ('T j13', 'R A15'), '040': ('T j16', 'R A18'), '041': ('T j18', 'R A20'), '042': ('T j19', 'R A21'), '043': ('T j20', 'R A22'), '044': ('T j4', 'R A6'), '045': ('R B6', 'R B9'), '046': ('T j5', 'R L+7'), '047': ('R L+12', 'R A12'), '048': ('R L+29', 'R L+35'), '049': ('R L+39', 'R A39'), '050': ('T j8', 'R L-10'), '051': ('R L-16', 'R A16'), '052': ('R L-29', 'R L-35'), '053': ('R L-40', 'R A40'), '054': ('T j9', 'T R+9'), '055': ('T R+15', 'R A17'), '056': ('T R+25', 'T j25'), '057': ('T f25', 'H f1'), '058': ('H j1', 'R A36'), '059': ('T j11', 'T R-11'), '060': ('T R-17', 'R A19'), '061': ('T R-26', 'T j26'), '062': ('T g26', 'H g2'), '063': ('H j2', 'R A37'), '064': ('T i19', 'T i27'), '065': ('T h27', 'H h3'), '066': ('H j3', 'R A38'), '067': ('R B22', 'R B35'), '068': ('T i4', 'R A41'), '069': ('T i6', 'R A42'), '070': ('R B14', 'R A43'), '071': ('R B15', 'R A44'), '072': ('R B18', 'R A45'), '073': ('R B20', 'R A46'), '074': ('T a1', 'L L+3'), '075': ('T a20', 'L L-22'), '076': ('L L-28', 'L L-34'), '077': ('L L+28', 'L L+34'), '078': ('L L+54', 'H L+19'), '079': ('L L-57', 'H L-22'), '080': ('H L+25', 'H R+25'), '081': ('H L-26', 'H R-26'), '082': ('H R+16', 'R R+51'), '083': ('H R-17', 'R R-52'), '084': ('R R-28', 'R R-34'), '085': ('R R+28', 'R R+34'), '086': ('L A10', 'L L-10'), '087': ('L A11', 'L L+11'), '088': ('L B11', 'L B12'), '089': ('L C11', 'L C12'), '090': ('L L-9', 'L L+9'), '091': ('L C17', 'L C21'), '092': ('L A39', 'L L-39'), '093': ('L A40', 'L L+40'), '094': ('L B40', 'L B41'), '095': ('L C40', 'L C41'), '096': ('L L-47', 'L L+47'), '097': ('L C46', 'L C50'), '098': ('R J18', 'R R-18'), '099': ('R J17', 'R R+17'), '100': ('R H17', 'R H16'), '101': ('R I17', 'R I16'), '102': ('R R-19', 'R R+19'), '103': ('R J11', 'R J7'), '104': ('R J46', 'R R-46'), '105': ('R J45', 'R R+45'), '106': ('R H45', 'R H44'), '107': ('R I45', 'R I44'), '108': ('R R-48', 'R R+48'), '109': ('R J39', 'R J35'), '110': ('L B21', 'L B30'), '111': ('L E30', 'T a28'), '112': ('T b28', 'H b17'), '113': ('L B50', 'L B52'), '114': ('L E52', 'H a17'), '115': ('H e17', 'H f17'), '116': ('R I35', 'R I30'), '117': ('R F30', 'T j28'), '118': ('T i28', 'H i17'), '119': ('R H7', 'H j17'), '120': ('MCP PB3', 'L A41'), '121': ('MCP PB4', 'L A42'), '122': ('MCP PB5', 'L A43'), '123': ('MCP PB6', 'L A44'), '124': ('MCP PB7', 'L A45'), '125': ('MCP VCC2', 'L L+36'), '126': ('MCP GND2', 'L L-37'), '127': ('L L-46', 'L L+46'), '128': ('MCP PH SDA', 'T b2'), '129': ('MCP PH SCL', 'T b3'), '130': ('MCP PA0', 'L A12'), '131': ('MCP PA1', 'L A13'), '132': ('MCP PA2', 'L A14'), '133': ('MCP PA3', 'L A15'), '134': ('MCP PA4', 'L A16'), '135': ('MCP PA5', 'R J16'), '136': ('MCP PA6', 'R J15'), '137': ('MCP PA7', 'R J14'), '138': ('MCP PB2', 'R J13'), '139': ('MCP PB1', 'R J12'), '140': ('MCP PB0', 'R J44'), '141': ('L B42', 'R H43'), '142': ('L B43', 'R H42'), '143': ('L B44', 'R H41'), '144': ('L B45', 'R H40'), 't1': ('T a15', 'H b8'), 't2': ('H a8', 'H a12'), 't3': ('H b12', 'T L-1'), 't4': ('T L-29', 'H b20'), 't5': ('H a20', 'H a24'), 't6': ('H b24', 'T a16'), 't7': ('T a15', 'H b8'), 't8': ('H a8', 'H a12'), 't9': ('H b12', 'R R+3'), 't10': ('R R-3', 'H b20'), 't11': ('H a20', 'H a24'), 't12': ('H b24', 'T a16'), 't19': ('T a17', 'H i8'), 't20': ('H j8', 'H j12'), 't21': ('H i12', 'L L+3'), 't22': ('L L-22', 'H i20'), 't23': ('H j20', 'H j24'), 't24': ('H i24', 'T a18'), 't13': ('L B41', 'T a11'), 't14': ('L B42', 'T a12'), 't15': ('L B43', 'T a15'), 't16': ('L B44', 'T a16'), 't17': ('L B45', 'T a17'), 't18': ('H g17', 'T j20')}
PROBES = [['T L-1', 'T L-29', True], ['T L+1', 'T L+29', True], ['T R-1', 'T R-29', True], ['T R+1', 'T R+29', True], ['L L-3', 'L L-31', True], ['L L-31', 'L L-33', False], ['L L-33', 'L L-61', True], ['L L+3', 'L L+31', True], ['L L+31', 'L L+33', False], ['L L+33', 'L L+61', True], ['L R-3', 'L R-31', True], ['L R-31', 'L R-33', False], ['L R-33', 'L R-61', True], ['L R+3', 'L R+31', True], ['L R+31', 'L R+33', False], ['L R+33', 'L R+61', True], ['R L-3', 'R L-31', True], ['R L-31', 'R L-33', False], ['R L-33', 'R L-61', True], ['R L+3', 'R L+31', True], ['R L+31', 'R L+33', False], ['R L+33', 'R L+61', True], ['R R-3', 'R R-31', True], ['R R-31', 'R R-33', False], ['R R-33', 'R R-61', True], ['R R+3', 'R R+31', True], ['R R+31', 'R R+33', False], ['R R+33', 'R R+61', True], ['H L-1', 'H L-29', True], ['H L+1', 'H L+29', True], ['H R-1', 'H R-29', True], ['H R+1', 'H R+29', True]]
POWER_PROBES = [('+ 망 연속', 13, 5, 'L L+3', 'R R+3', True, ['077', '078', '080', '082', '085', 't19', 't20', 't21', 't7', 't8', 't9']), ('− 망 연속', 19, 6, 'L L-22', 'R R-3', True, ['076', '079', '081', '083', '084', 't22', 't23', 't24', 't10', 't11', 't12']), ('+/− 분리', 13, 19, 'L L+3', 'L L-22', False, ['076', '077', '078', '079', '080', '081', '082', '083', '084', '085', 't21', 't22'])]

PINS = range(4,28)


def refs(numbers):
    return ' · '.join(f'#{n} {LINKS[n][0]}→{LINKS[n][1]}' for n in dict.fromkeys(numbers))


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(*args):
    return subprocess.check_output([str(v) for v in args], text=True, timeout=6).strip()


class Board:
    """Claim only BCM 4..27. The OS owns SDA/SCL throughout."""
    def __init__(self):
        self.h = self.bus = None
        self.mode = {}
        self.address = int(os.environ.get('ADDR','0x27'),0)
        check(self.address==0x27, '주소가 0x27과 다름. DIP·실크 확인 후 중단')
        self.wait = time.sleep
        self.now = time.monotonic

    def start(self, mcp):
        if mcp:
            try:
                from smbus import SMBus
            except ImportError:
                self.bus = None
            else:
                self.bus = SMBus(1)
        modes = dict((int(k),v.lower()) for k,v in re.findall(
            r'^\s*(\d+):\s*(\w+)',command('pinctrl','get','4-27'),re.M))
        bad = {p:modes.get(p,'?') for p in PINS if modes.get(p)!='ip'}
        check(not bad, f'입력 이외 모드 {bad}. SPI·UART·오버레이·다른 GPIO 사용자를 확인하고 재부팅')
        import lgpio
        self.lg=lgpio
        for n in (0,4):
            try:
                h=lgpio.gpiochip_open(n)
            except Exception:
                continue
            try:
                label=str(lgpio.gpio_get_chip_info(h)[3]).lower()
            except Exception:
                label=''
            if any(k in label for k in ('bcm2835','bcm2711','rp1')):
                self.h=h
                print(f'gpiochip{n} {label} · GPIO4–27 ip')
                return
            lgpio.gpiochip_close(h)
        raise RuntimeError('gpiochip0·4 탐지 실패. gpio 그룹 권한 확인')

    def reg(self, r, v=None):
        if self.bus is not None:
            if v is None:
                return self.bus.read_byte_data(self.address,r)
            self.bus.write_byte_data(self.address,r,v)
        elif v is None:
            return int(command('i2cget','-y',1,hex(self.address),hex(r),'b'),16)
        else:
            command('i2cset','-y',1,hex(self.address),hex(r),hex(v),'b')

    def claim(self,g,mode):
        check(g in PINS,'허용 GPIO 범위 밖')
        if self.mode.get(g)==mode:
            return
        if g in self.mode:
            self.lg.gpio_free(self.h,g)
            del self.mode[g]
        if isinstance(mode,int):
            check(not any(isinstance(v,int) for v in self.mode.values()),'GPIO 동시 출력 차단')
            self.lg.gpio_claim_output(self.h,g,mode)
        else:
            flag={'up':self.lg.SET_PULL_UP, 'down':self.lg.SET_PULL_DOWN, 'none':self.lg.SET_PULL_NONE}[mode]
            self.lg.gpio_claim_input(self.h,g,flag)
        self.mode[g]=mode

    def drive(self,g,v):
        if isinstance(self.mode.get(g),int):
            self.lg.gpio_write(self.h,g,v)
            self.mode[g]=v
        else:
            self.claim(g,v)

    def read(self,g):
        return self.lg.gpio_read(self.h,g)

    def close(self):
        errors=[]
        if self.h is not None:
            for g in list(self.mode):
                try:
                    self.claim(g,'none')
                    self.lg.gpio_free(self.h,g)
                    del self.mode[g]
                except Exception as exc:
                    errors.append(str(exc))
            try:
                self.lg.gpiochip_close(self.h)
            except Exception as exc:
                errors.append(str(exc))
        if self.bus is not None:
            self.bus.close()
        check(not errors,'GPIO 입력 복귀 오류 '+str(errors))


def off(b):
    try:
        b.reg(0,255)
    finally:
        b.reg(1,255)


def write_word(b,base,value):
    for port in range(2):
        v = (value >> (8*port)) & 255
        b.reg(base+port,v)
        check(b.reg(base+port)==v,f'MCP {base+port:#04x} 읽기 불일치')


def read_word(b,base):
    return b.reg(base) | b.reg(base+1)<<8


def en_read(b,modules):
    levels=read_word(b,0x12)
    for m in modules:
        if not levels & (1<<CTRL[m]['EN']):
            raise RuntimeError(m+' EN 해제 LOW · '+refs(PULL[m]+CONTROL_PATH[m]['EN']+SUPPLY[m]))


def select(b,channels,enabled):
    # Release first. Preload addresses with every EN high, then direction,
    # then assert the requested ENs. Released ENs rely on board pull-ups.
    off(b)
    value=EN_MASK
    outputs=0
    for m,c in channels.items():
        value |= LATCH[m][c]
        outputs |= sum(1<<CTRL[m]['S'+str(i)] for i in range(4))
    active=sum(1<<CTRL[m]['EN'] for m in enabled)
    write_word(b,0x14,value)
    write_word(b,0,0xffff ^ (outputs|active))
    if active:
        write_word(b,0x14,value & ~active)
    b.wait(.001)


def sample(b,tx,rx,follows,diagnose=False):
    failures=[]
    try:
        for level,pull in [(1,'down'),(0,'up')]:
            b.claim(rx,pull)
            b.drive(tx,1-level)
            b.wait(.001)
            b.drive(tx,level)
            start=b.now()
            b.wait(.005)
            observed=b.read(rx)
            elapsed=(b.now()-start)*1000
            want=level if follows else 1-level
            if observed!=want or (diagnose and elapsed>20):
                b.wait(max(0,.500-(b.now()-start)))
                late=b.read(rx)
                delayed=(b.now()-start)*1000
                failures.append(f'기대 {want}, {elapsed:.1f} ms {observed}, {delayed:.1f} ms {late}')
    finally:
        try:
            b.claim(tx,'none')
        finally:
            b.claim(rx,'none')
    return ' / '.join(failures)


STOP_RAIL='멈추고 Claude에게 알린다. 레일 이음 설계를 고쳐야 한다.'


def rail_measure(b,pins,tx,rx,location):
    """Check the unpowered fixture first. Disable every pull before returning."""
    try:
        for pull,want in [('up',1),('down',0)]:
            for g in pins:
                b.claim(g,pull)
            b.wait(.005)
            for g in pins:
                actual=b.read(g)
                check(actual==want, f'{location} · GPIO{g} 풀 기대 {want} 실측 {actual} · 전원 접촉 의심, 출력 금지')
        for g in pins:
            b.claim(g,'none')
        levels=[]
        for v,pull in [(1,'down'),(0,'up')]:
            b.claim(rx,pull)
            b.drive(tx,v)
            b.wait(.005)
            levels.append('hi' if b.read(rx) else 'lo')
        return '/'.join(levels)
    finally:
        b.claim(tx,'none')
        for g in pins:
            b.claim(g,'none')


def rail_checks(b,s,probe,walk):
    pins=(5,6) if s==0 else (5,6,13,19)
    if s==0:
        tests=[('t3 / t4',5,6,a,z,same,[]) for a,z,same in PROBES]
    else:
        tests=POWER_PROBES
        print('1a · #074·#075를 모두 뺀 상태에서만 측정 · 네 탐침은 한 번만 배치')
        print('GPIO13 L L+3 · GPIO5 R R+3 · GPIO19 L L-22 · GPIO6 R R-3')
    count=len(tests)
    pos=0 if walk else probe-1
    done,skipped,errors=set(),set(),[]
    try:
        while pos<count:
            label,tx,rx,a,z,same,suspects=tests[pos]
            expected='hi/lo' if same else 'lo/hi'
            site=f'{pos+1:02} {label} · {a} / {z} · GPIO{tx}→{rx}'
            print(f'{site} · 기대 {expected}')
            if walk:
                for g in pins:
                    b.claim(g,'none')
                key=input('GPIO 입력 대기 · Enter 측정 / r 이전 구간 다시 / s 건너뜀 / q 끝 > ').strip().lower()
                if key=='q':
                    break
                if key=='r':
                    pos=max(0,pos-1)
                    done.discard(pos)
                    skipped.discard(pos)
                    continue
                if key=='s':
                    skipped.add(pos)
                    pos+=1
                    continue
                if key:
                    print('Enter, r, s, q 중 하나를 입력하세요.')
                    continue
            try:
                actual=rail_measure(b,pins,tx,rx,site)
            except RuntimeError as exc:
                errors.append(str(exc))
                break
            print(f'기대 {expected} · 실측 {actual}')
            if actual!=expected:
                hint=refs(suspects) if suspects else f't3 H b12→{a} · t4 {z}→H b20'
                errors.append(f'{site} · 기대 {expected} 실측 {actual} · {hint}')
                break
            done.add(pos)
            if not walk:
                print(f'{pos+1:02} {a} / {z} '+('도통 ' if same else '분리 ')+actual)
                break
            pos+=1
    finally:
        if walk:
            omitted=', '.join(f'{i+1:02}' for i in sorted(skipped)) or '없음'
            print(f'요약 · 일치 {len(done)}/{count} · 건너뜀 {omitted} · 불일치 {len(errors)}')
        for error in errors:
            print('FAIL',error)
    if errors:
        raise RuntimeError(('1a 중단 · #074·#075 연결 금지. ' if s else '')+STOP_RAIL)
    check(not walk or len(done)==count,'미완료 · 다음 단계 진행 금지'+(' · #074·#075 연결 금지' if s else ''))


def initial_checks(b,s,probe,walk=False):
    if s==0 or (s==1 and walk):
        return rail_checks(b,s,probe,walk)
    if s==1:
        for i,(g,pull,v) in enumerate([(5,'down',1),(6,'up',0)]):
            b.claim(g,pull)
            b.wait(.01)
            check(b.read(g)==v, f'전원 GPIO{g} 기대 {v} · '+refs(POWER1[i]+(['t7','t8','t9'] if i==0 else ['t10','t11','t12'])))
        print('R 끝 GPIO5 hi · GPIO6 lo')
    if s==2:
        for g in TAP:
            b.claim(g,'down')
        mask=sum(1<<v[0] for v in TAP.values())
        write_word(b,0x14,EN_MASK)
        write_word(b,0,0xffff ^ mask)
        for high in [None,*TAP]:
            value=EN_MASK & ~mask
            if high is not None:
                value |= 1<<TAP[high][0]
            write_word(b,0x14,value)
            b.wait(.005)
            for g,(bit,n,t) in TAP.items():
                if b.read(g)!=int(high==g):
                    raise RuntimeError(f'GPIO{g} 납땜 판독 · '+refs([n,t]+([TAP[high][1]] if high else [])))
        off(b)
        print('납땜 제어선 5/5')


def screen(b,diagnose,modules):
    # Pins unable to track a weak pull are never driven.
    unsafe=set()
    for pull,v in [('up',1),('down',0)]:
        for g in PINS:
            b.claim(g,pull)
        b.wait(.02)
        for g in PINS:
            if b.read(g)!=v:
                unsafe.add(g)
    for g in PINS:
        b.claim(g,'none')
    if unsafe:
        for g in sorted(unsafe):
            lines=[n for m in modules for n in BRANCH[m].get(g,[])]
            if len(modules)==1 and g==RECEIVER:
                lines+=['t18']
            print(f'FAIL GPIO{g} 풀 판독 고정 · 출력 금지 · Pi 핀/공통 배선 확인 · '+(refs(lines) or '아직 연결하지 않은 핀'))
        check(diagnose,'고정 핀 또는 전원 접촉. 전원을 분리해 점검')
    return unsafe


def suspects(m,g):
    return (BRANCH[m].get(g,[]) + BUS[m] + sum(CONTROL_PATH[m].values(),[]) + SUPPLY[m]+PULL[m])


def single(b):
    m='L1'
    blank=next(c for c in range(16) if c not in CHANNEL[m].values())
    for g,c in CHANNEL[m].items():
        for name,selected,enable,expect in [('양성',c,[m],True),('빈 채널',blank,[m],False),('EN 해제',c,[],False)]:
            select(b,{m:selected},enable)
            if not enable:
                en_read(b,[m])
            error=sample(b,g,RECEIVER,expect)
            if error:
                raise RuntimeError(f'GPIO{g}→{m}.C{selected} {name} {error} · '+refs(suspects(m,g)+['t18']))
    print('L1 12/12 · 빈 채널·EN 해제 차단')


def routes(s):
    pairs={4:[('L1','L2')],5:[('R1','L1'),('R1','L2')],
           6:[('R1','R2'),('L1','R2'),('L2','R1')],
           7:[('L1','L2'),('R1','R2'),('L1','R2'),('L2','R1')]}[s]
    for a,z in pairs:
        for m,n in [(a,z),(z,a)]:
            for tx in CHANNEL[m]:
                for rx in CHANNEL[n]:
                    if tx!=rx:
                        yield tx,rx,m,n


def pair_checks(b,s,unsafe,diagnose):
    count=skipped=0
    faults=defaultdict(set)
    off_tests=set()
    for tx,rx,m,n in routes(s):
        if tx in unsafe or rx in unsafe:
            skipped+=1
            continue
        channels={m:CHANNEL[m][tx],n:CHANNEL[n][rx]}
        if (m,n) not in off_tests:
            print(f'{m}→{n} 시험 중 · 완료 {count}경로',flush=True)
            off_tests.add((m,n))
            for enabled in ([m],[n]):
                select(b,channels,enabled)
                error=sample(b,tx,rx,False,diagnose)
                if error:
                    raise RuntimeError(f'{m}/{n} EN 차단 실패 {error} · '+refs(suspects(m,tx)+suspects(n,rx)))
        select(b,channels,[m,n])
        error=sample(b,tx,rx,True,diagnose)
        count+=1
        if error:
            if len(faults)<3:
                print(f'FAIL GPIO{tx}→{m}.C{channels[m]} / {n}.C{channels[n]}→GPIO{rx} · {error} · '+refs(suspects(m,tx)+suspects(n,rx)))
            faults[tx,rx].add((m,n))
            if s<7:
                break
    print(f'경로 {count} · 실패 {sum(map(len,faults.values()))} · 제외 {skipped}')
    if s==7:
        one=[k for k,v in faults.items() if len(v)==1]
        both=[k for k,v in faults.items() if len(v)==2]
        if one:
            print('경로 한쪽만 실패 · 지그 가지/제어/접점 의심',len(one),'쌍')
            a,z=one[0]
            m,n=next(iter(faults[a,z]))
            print(f'GPIO{a}→{z} {m}/{n} · '+refs(BRANCH[m][a]+BRANCH[n][z]))
        if both:
            print('두 경로 실패 · Pi 핀 또는 공통 배선 의심',len(both),'쌍')
            for index,side in enumerate(['송신','수신']):
                g=max(PINS,key=lambda p:sum(key[index]==p for key in both))
                total=sum(key[index]==g for key in both)
                if total>=2:
                    print(f'{side} GPIO{g} · 상대 {total}개 · 정상 Pi와 비교 · '+refs(sum((BRANCH[m].get(g,[]) for m in MUX),[])))
    check(not faults and not unsafe,'경로 실패 또는 안전 제외. 결과로 고장을 단정하지 마세요')


def run(b,stage,probe=1,walk=False):
    diagnose=stage=='diag'
    s=7 if stage in ('all','diag') else int(stage)
    has_mcp=s>=2
    failed=False
    try:
        b.start(has_mcp)
        if has_mcp:
            initial=read_word(b,0) if s==2 else None
            off(b)
            check(read_word(b,0)==0xffff, 'IODIR 해제 실패')
            if s==2:
                check(initial==0xffff,'기동 IODIR 불일치. 전원 분리 후 재점검')
                print('0x27 · IODIR 0xff 0xff')
        for g in PINS:
            b.claim(g,'none')
        if s<=2:
            initial_checks(b,s,probe,walk)
        else:
            modules=MUX[:s-2]
            b.wait(.005)
            en_read(b,modules)
            unsafe=screen(b,diagnose,modules)
            if s==3:
                single(b)
            else:
                pair_checks(b,s,unsafe,diagnose)
    except (Exception,KeyboardInterrupt) as exc:
        failed=True
        print('FAIL',str(exc) or type(exc).__name__+' 중단')
        if has_mcp and (isinstance(exc,(OSError,subprocess.SubprocessError)) or 'IODIR' in str(exc) or 'MCP' in str(exc)):
            print('0x27 · 전원/I²C · '+refs(MCP_LINES))
    finally:
        # Do not let a repeated Ctrl-C interrupt the two independent cleanups.
        saved={}
        if isinstance(b,Board):
            for sig in (signal.SIGINT,signal.SIGHUP,signal.SIGTERM):
                saved[sig]=signal.signal(sig,signal.SIG_IGN)
        if has_mcp:
            try:
                off(b)
                check(read_word(b,0)==0xffff,'IODIR')
            except (Exception,KeyboardInterrupt) as exc:
                failed=True
                print('FAIL OFF 복구 불확실. 전원 분리',exc,refs(MCP_LINES))
        try:
            b.close()
        except (Exception,KeyboardInterrupt) as exc:
            failed=True
            print('FAIL GPIO 복귀 불확실. 전원 분리',exc)
        for sig,handler in saved.items():
            signal.signal(sig,handler)
    if not failed:
        name='1a' if walk and s==1 else stage
        print(f'PASS {name} · '+('MUX OFF · ' if has_mcp else '')+'GPIO 입력')
    return int(failed)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage',choices=[str(i) for i in range(8)]+['all','diag'])
    parser.add_argument('probe',nargs='?',type=int,choices=range(1,len(PROBES)+1))
    parser.add_argument('--walk',action='store_true',help='0 무전원 레일 32구간 또는 1a 전원선 연결 전 3항목')
    args=parser.parse_args()
    if args.walk and (args.stage not in ('0','1') or args.probe is not None):
        parser.error('--walk는 0 또는 1 뒤에 단독으로 사용합니다.')
    if args.probe is not None and args.stage!='0':
        parser.error('단일 탐침 번호는 0단계 전용입니다.')
    def interrupt(*_):
        raise KeyboardInterrupt
    for sig in (signal.SIGTERM,signal.SIGHUP):
        signal.signal(sig,interrupt)
    os.environ['PATH']=os.environ.get('PATH','')+':/usr/sbin'
    try:
        return run(Board(),args.stage,args.probe or 1,args.walk)
    except (Exception,KeyboardInterrupt) as exc:
        print('FAIL',exc)
        return 1


if __name__=='__main__':
    sys.exit(main())
