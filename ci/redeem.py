"""Pipeline runner for blshift.

blshift handles login and the HTTP session. This script supplies what no longer
works in blshift 1.9.0:
  * a live code feed (shift.orcicorn.com has been shut down)
  * the actual redemption: blshift only looks a code up, it never submits it
  * exit codes a pipeline can trust
"""

import json
import os
import re
import sys
import time
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from blshift.shift import Shift

BASE = 'https://shift.gearboxsoftware.com/'
FEED = 'https://raw.githubusercontent.com/ugoogalizer/autoshift-codes/main/shiftcodes.json'
CODE_RE = re.compile(r'^[A-Z0-9]{5}(-[A-Z0-9]{5}){4}$')
FEED_PLATFORMS = {'PLAYSTATION': 'playstation', 'XBOX': 'xbox', 'STEAM': 'steam', 'EPIC': 'epic'}

# Finished with: never try these again. Everything else is retried next run.
FINAL = {'REDEEMED', 'ALREADY_REDEEMED', 'EXPIRED', 'INVALID', 'NOT_FOR_PLATFORM'}
# No point continuing this run once one of these comes back.
STOP = {'RATE_LIMITED', 'TRY_LATER'}


def is_expired(entry):
	if entry.get('expired') is True:
		return True
	try:
		return datetime.strptime(entry.get('expires', ''), '%b %d, %Y').date() < date.today()
	except (TypeError, ValueError):
		return False  # "Unknown": let SHiFT decide


def feed_codes(platform, game):
	resp = requests.get(FEED, timeout=15)
	resp.raise_for_status()
	wanted = {'universal', FEED_PLATFORMS.get(platform, platform.lower())}
	found = {}
	for entry in resp.json()[0]['codes']:
		code = entry['code'].strip().upper()
		if (CODE_RE.match(code) and entry['platform'].lower() in wanted
				and game in ('All', entry['game']) and not is_expired(entry)):
			found.setdefault(code, f"{entry['game']}: {entry['reward']}")
	return found


def classify(text):
	"""map a SHiFT message to a status"""
	low = text.lower()
	for needle, status in (
		('already', 'ALREADY_REDEEMED'),
		('expired', 'EXPIRED'),
		('does not exist', 'INVALID'),
		('not available', 'NOT_FOR_PLATFORM'),
		('launch a shift', 'TRY_LATER'),
		('too many', 'RATE_LIMITED'),
		('success', 'REDEEMED'),
		('failed', 'FAILED'),
	):
		if needle in low:
			return status
	return 'UNKNOWN'


def csrf_headers(html):
	meta = BeautifulSoup(html, 'html.parser').find('meta', attrs={'name': 'csrf-token'})
	if not meta:
		raise RuntimeError('SHiFT page has no CSRF token; the site may have changed')
	return {'x-csrf-token': meta['content'], 'X-Requested-With': 'XMLHttpRequest'}


def submit(session, data):
	"""post one redemption form and wait for the verdict"""
	resp = session.post(urljoin(BASE, 'code_redemptions'), data=data,
	                    headers={'Referer': urljoin(BASE, 'code_redemptions/new')}, timeout=20)
	if resp.status_code == 429:
		return 'RATE_LIMITED'
	resp.raise_for_status()
	soup = BeautifulSoup(resp.text, 'html.parser')
	pending = soup.find(id='check_redemption_status')
	if pending and pending.get('data-url'):
		headers = csrf_headers(resp.text)
		for _ in range(15):
			poll = session.get(urljoin(BASE, pending['data-url']), headers=headers, timeout=20)
			poll.raise_for_status()
			text = poll.json().get('text')
			if text:
				return classify(text)
			time.sleep(1)
		return 'UNKNOWN'
	alert = soup.select_one('.alert')
	return classify(alert.get_text(' ', strip=True)) if alert else 'UNKNOWN'


def redeem(shift, code, game):
	session = shift.session
	page = session.get(urljoin(BASE, 'code_redemptions/new'), timeout=20)
	page.raise_for_status()
	resp = session.get(urljoin(BASE, 'entitlement_offer_codes'), params={'code': code},
	                   headers=csrf_headers(page.text), timeout=20)
	resp.raise_for_status()

	soup = BeautifulSoup(resp.text, 'html.parser')
	offers = []
	for form in soup.find_all('form', class_='new_archway_code_redemption'):
		service = form.find(id='archway_code_redemption_service')
		if service and shift.platform.value in service.get('value', ''):
			heading = form.find_previous('h2')
			data = {i['name']: i.get('value', '') for i in form.find_all('input') if i.get('name')}
			offers.append((heading.get_text(strip=True) if heading else '', data))
	if not offers:
		if soup.find('form', class_='new_archway_code_redemption'):
			return 'NOT_FOR_PLATFORM'
		return classify(soup.get_text(' ', strip=True))

	# One code can cover several games. Honour the chosen game when it is listed.
	offers = [o for o in offers if o[0] == game] or offers
	results = []
	for _, data in offers:
		results.append(submit(session, data))
		if results[-1] in STOP:
			break
	# Report an unfinished result first so the code is retried.
	unfinished = [r for r in results if r not in FINAL]
	return unfinished[0] if unfinished else ('REDEEMED' if 'REDEEMED' in results else results[0])


def summarise(rows, note):
	path = os.environ.get('GITHUB_STEP_SUMMARY')
	if not path:
		return
	with open(path, 'a', encoding='utf-8') as fp:
		fp.write(f'### SHiFT codes\n\n{note}\n\n')
		if rows:
			fp.write('| Code | Reward | Result |\n|---|---|---|\n')
			for code, reward, status in rows:
				fp.write(f"| `{code}` | {reward.replace('|', '/')} | {status} |\n")


def main():
	env = os.environ
	platform = env.get('SHIFT_PLATFORM', 'XBOX').upper()
	game = env.get('SHIFT_GAME') or 'All'
	dry_run = env.get('DRY_RUN', 'false').lower() == 'true'
	limit = int(env.get('MAX_CODES') or 15)
	delay = float(env.get('DELAY_SECONDS') or 5)
	state_file = Path(env.get('SHIFT_CACHE_DIR') or 'shift-state', 'tried.json')

	manual = [c for c in re.split(r'[\s,]+', env.get('SHIFT_CODES', '').upper()) if c]
	bad = [c for c in manual if not CODE_RE.match(c)]
	if bad:
		sys.exit(f"Not valid SHiFT codes: {', '.join(bad)}")

	state = json.loads(state_file.read_text()) if state_file.exists() else {}
	key = f'{platform}|{game}'
	tried = set(state.get(key, []))

	if manual:
		codes = dict.fromkeys(manual, 'entered manually')
	else:
		codes = {c: r for c, r in feed_codes(platform, game).items() if c not in tried}
	batch = list(codes.items())[:limit]
	note = f'{platform}, {game}: {len(codes)} to try, {len(batch)} in this run.'
	print(note)

	if dry_run or not batch:
		rows = [(c, r, 'dry run') for c, r in batch]
		for code, reward, _ in rows:
			print(f'  {code}  {reward}')
		summarise(rows, note)
		return 0

	user, password = env.get('SHIFT_USERNAME'), env.get('SHIFT_PASSWORD')
	if not (user and password):
		sys.exit('SHIFT_USERNAME and SHIFT_PASSWORD must be set as repository secrets')

	shift = Shift(Shift.Platforms[platform].value)
	try:
		shift.login(user, password)
	except Exception as err:  # blshift raises several types here, incl. IndexError
		sys.exit(f'SHiFT login failed ({type(err).__name__}: {err})')

	rows = []
	for n, (code, reward) in enumerate(batch):
		if n:
			time.sleep(delay)
		try:
			status = redeem(shift, code, game)
		except requests.exceptions.RetryError:
			status = 'RATE_LIMITED'
		except Exception as err:
			print(f'  {code}: {type(err).__name__}: {err}')
			status = 'ERROR'
		print(f'  {code}  {reward}: {status}', flush=True)
		rows.append((code, reward, status))
		if status in FINAL:
			tried.add(code)
			state[key] = sorted(tried)
			state_file.parent.mkdir(parents=True, exist_ok=True)
			state_file.write_text(json.dumps(state))
		if status in STOP:
			print(f'::warning::Stopped early: {status}. Remaining codes will be tried next run.')
			break
	shift.logout()

	summarise(rows, note)
	counts = Counter(r[2] for r in rows)
	print(', '.join(f'{k}: {v}' for k, v in counts.items()))
	broken = sum(counts[s] for s in ('UNKNOWN', 'ERROR', 'FAILED'))
	if broken:
		print(f'::error::{broken} code(s) did not get a clear result from SHiFT')
	return 1 if broken else 0


if __name__ == '__main__':
	sys.exit(main())
