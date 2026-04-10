#!/bin/bash
# Actualiza la base de datos con precios frescos y despliega en Render.
#
# Uso manual:   bash update.sh
# Cron diario:  0 3 * * * cd /home/iam/PROYECTOS/validar-ideas/supermercados && bash update.sh >> logs/update.log 2>&1
#
# Requiere:
#   RENDER_API_KEY  — en /home/iam/PROYECTOS/validar-ideas/render-api.txt
#   RENDER_SERVICE_ID — srv-d7cfeo57vvec73b5qob0 (supermercados-api)

set -e
cd "$(dirname "$0")"

mkdir -p logs
LOG="logs/update_$(date +%Y%m%d_%H%M%S).log"
exec > >(tee -a "$LOG") 2>&1

echo "=============================="
echo "Inicio: $(date)"
echo "=============================="

python3.10 scripts/run_scraper.py --supermarket mercadona --all-stores
python3.10 scripts/run_scraper.py --supermarket dia
python3.10 scripts/run_scraper.py --supermarket alcampo
python3.10 scripts/run_scraper.py --supermarket carrefour
python3.10 scripts/run_scraper.py --supermarket condis

echo ""
echo "=============================="
echo "Scrapers completados: $(date)"
echo "Subiendo DB a GitHub..."
echo "=============================="

git add -f supermercados.db
git commit -m "chore: update DB $(date +%Y-%m-%d)"
git push

echo ""
echo "=============================="
echo "Triggering deploy en Render..."
echo "=============================="

RENDER_API_KEY=$(cat /home/iam/PROYECTOS/validar-ideas/render-api.txt 2>/dev/null | tr -d '[:space:]')
RENDER_SERVICE_ID="srv-d7cfeo57vvec73b5qob0"

if [ -z "$RENDER_API_KEY" ]; then
    echo "AVISO: No se encontró render-api.txt, saltando deploy de Render."
else
    DEPLOY_RESPONSE=$(curl -s --request POST \
        --url "https://api.render.com/v1/services/${RENDER_SERVICE_ID}/deploys" \
        --header "Authorization: Bearer ${RENDER_API_KEY}" \
        --header "Content-Type: application/json" \
        --data '{"clearCache": "do_not_clear"}')

    DEPLOY_ID=$(echo "$DEPLOY_RESPONSE" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('id','error'))" 2>/dev/null)
    DEPLOY_STATUS=$(echo "$DEPLOY_RESPONSE" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('status','unknown'))" 2>/dev/null)

    echo "Deploy iniciado: id=${DEPLOY_ID} status=${DEPLOY_STATUS}"
    echo "Dashboard: https://dashboard.render.com/web/${RENDER_SERVICE_ID}"
fi

echo ""
echo "=============================="
echo "Fin: $(date)"
echo "=============================="
