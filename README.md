# Crypto paper trader

A live website that scores crypto news, whale trades and price trend, and paper
trades on the result. Pretend money only. Not financial advice.

## Put it online (Render)

1. Create a GitHub repository and upload every file in this folder to its top level.
2. In Render, choose New, then Blueprint, and pick that repository.
3. Click Deploy. Your address ends in `.onrender.com`.

On the free plan the site sleeps after 15 minutes without visitors, and the paper
accounts reset when it does. To keep them, use a paid plan with a disk and set the
`DATA_DIR` environment variable to the disk's mount path.

## Run it on your computer

    python crypto_site.py
