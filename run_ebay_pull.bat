@echo off
cd /d C:\Users\Fei\Card-Board-Master\Card-Board-MasterMind
set PYTHONUTF8=1
python main.py --ebay-pullorders --quiet >> logs\pull.log 2>&1
python main.py --ebay-pullorders --account 2 --quiet >> logs\pull.log 2>&1
python main.py --ebay-neworders --quiet >> logs\pull_new_api.log 2>&1
python -m importer.shared_stock --send --quiet >> logs\shared_stock.log 2>&1
python -m importer.copy_prices --send --quiet >> logs\copy_prices.log 2>&1
