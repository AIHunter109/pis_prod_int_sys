workspace/                          # [PLAIN FOLDER] Local/dev workspace root
│
├── pis-repo/                         # [GIT REPO] Your PIS + APS repo (origin -> new PIS repo)
│   ├── docker-compose.yml            #   PIS service + PostgreSQL stack
│   ├── Dockerfile
│   ├── aps/                          #   Existing APS scheduling logic
│   ├── mes_bridge/                   #   MES event/API ingestion & normalization
│   ├── pis/                          #   PIS analytics, OEE/rollups, snapshots
│   ├── api/                          #   Immediate summary & query endpoints (for Flow)
│   └── webhooks/                     #   Outbound business/summary webhooks (to ERPNext)
│
├── mes-repo/                         # [GIT REPO] Colleague's MES repo (separate remote/owner)
│   ├── docker-compose.yml            #   Colleague's MES stack
│   ├── Dockerfile
│   └── ...                           #   MES execution app & shop-floor logic
│
├── erpnext-stack/                    # [GIT REPO or PLAIN FOLDER] ERPNext + Frappe Flow
│   ├── docker-compose.yml            #   (or Frappe/ERPNext container setup)
│   └── apps/
│       └── mes_oee / mes_web / flow  #   ERPNext DocTypes, UI, and Frappe Flow @tools
│
└── pis_frappe_flow_plan.md           # [FILE / DOCS FOLDER] Architecture & data-tracer notes