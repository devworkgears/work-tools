# bom-cost

Type: component

Roll up product cost from a bill of materials and per-part costs; try part swaps, tooling cost allocation and cost-version comparison in a browser UI.

## Run

- Windows zip: extract `bom-cost-win64.zip` and double-click `bom-cost\start.bat`. The UI opens in the browser and the console window is minimized; close that window to stop. Data is stored in `bom-cost\data\bom-cost.sqlite`.
- Cost sheet without a study: on the first screen, pick products with the product search behind the cost-sheet button. Or drop a list of product codes (.txt, .csv or .xlsx, first column) onto `bom-cost\excel.bat`. It writes an Excel workbook with the parts, unit costs and the roll-up as formulas, using the BOM imported in the UI. With Python: `python -m bomcost.sheet --db bom-cost.sqlite codes.txt`.
- Python 3.12: `python -m bomcost.app --db bom-cost.sqlite` in this folder. Reading .xlsx needs openpyxl (`python -m pip install -r requirements.txt`).
- Build the zip: `python3 build_dist.py --cache <folder with the embeddable Python zip and wheels>` → `dist/bom-cost-win64.zip`

## light

A small version that only writes the cost workbook (`light/`).

- Windows zip: extract `bom-cost-light-win64.zip` (release tag `bom-cost-light-vX.Y.Z`) and double-click `bom-cost-light\start.bat`. Imported data is kept in `bom-cost-light\app\data`.

- `light/cost_sheet.py` runs alone: `python cost_sheet.py --items <file> --lines <file> --costs <file> --volumes <file> --adjustment 10 --indirect 20 --out out.xlsx [--whole] <product codes>` (each file .csv or .xlsx).
- `light/app.py` opens a browser page to import the four tables, set rates and labels, write the workbook, and export a copy of `cost_sheet.py` with the labels applied. Imported data is kept in `light/data/`. Deleting `light/header_guess.py` turns off the column guessing.
- Build the zip: `python3 light/build_zip.py --cache <folder with the embeddable Python zip and wheels>` → `light/dist/bom-cost-light-win64.zip`

## excel

A version that only opens the product search, writes the same cost workbook, and keeps the import dialog and the settings page (`excel/`).

- Windows zip: extract `bom-cost-excel-win64.zip` (release tag `bom-cost-excel-vX.Y.Z`) and double-click `bom-cost-excel\start.bat`. Data is stored in `bom-cost-excel\data\bom-cost.sqlite`.
- Python 3.12: `python -m bomexcel.app --db bom-cost.sqlite` in `excel/`.
- Build the zip: `python3 excel/make_zip.py --cache <folder with the embeddable Python zip and wheels>` → `excel/dist/bom-cost-excel-win64.zip`
