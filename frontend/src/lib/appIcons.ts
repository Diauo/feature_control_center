import {
  AppWindow,
  Barcode,
  Boxes,
  ClipboardList,
  Database,
  FileSpreadsheet,
  Layers,
  LayoutGrid,
  Package,
  Printer,
  QrCode,
  ScanBarcode,
  Search,
  ShoppingBag,
  Store,
  Table,
  Tag,
  Truck,
  Warehouse,
  Wrench,
} from '@lucide/vue'
import type { Component } from 'vue'

const ICON_MAP: Record<string, Component> = {
  'app-window': AppWindow,
  barcode: Barcode,
  boxes: Boxes,
  'clipboard-list': ClipboardList,
  database: Database,
  'file-spreadsheet': FileSpreadsheet,
  layers: Layers,
  'layout-grid': LayoutGrid,
  package: Package,
  printer: Printer,
  'qr-code': QrCode,
  'scan-barcode': ScanBarcode,
  search: Search,
  'shopping-bag': ShoppingBag,
  store: Store,
  table: Table,
  tag: Tag,
  truck: Truck,
  warehouse: Warehouse,
  wrench: Wrench,
}

export function resolveAppIcon(name: string | undefined): Component {
  return ICON_MAP[(name ?? '').toLowerCase()] ?? LayoutGrid
}
