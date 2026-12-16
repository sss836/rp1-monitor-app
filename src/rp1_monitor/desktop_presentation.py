"""Qt-wide presentation shared by the whole-robot shell and its dialogs."""
SURFACE_STYLE = """
QFrame#sidebar {background:qlineargradient(x1:0,y1:0,x2:0.4,y2:1,stop:0 #152f51,stop:1 #101e32);border-radius:10px;}
QPushButton#nav {border-radius:7px;padding:6px 9px;color:#e3ecfb;}
QPushButton#nav:checked {background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #285ca6,stop:1 #21487c);color:white;border:1px solid #3971b5;border-left:3px solid #93c8ff;}
QPushButton#nav:hover:!checked {background:#203f65;}
QLabel#navGroup {color:#a5bcda;font-size:12px;font-weight:600;}
QFrame#healthCard, QFrame#robotOverview, QFrame#deviceContext {background:white;border:1px solid #dce6f4;border-radius:12px;}
QFrame#healthCard QLabel#healthValue {color:#103d82;font-size:31px;font-weight:700;}
QFrame#healthCard QLabel#sectionTitle {color:#1a355d;font-size:15px;}
QLabel#recordChip {background:#eef4fd;border:1px solid #dfe9fb;padding:5px 9px;color:#365586;border-radius:7px;font-size:12px;}
QLabel#captureScope {font-size:12px;color:#4b668b;}
QLabel#trendEmpty {color:#51688a;background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #f4f8ff,stop:1 #fbfdff);border:1px dashed #c7d8ee;border-radius:8px;padding:12px;}
QHeaderView::section {background:#eff5fc;color:#274569;border:0;border-right:1px solid #dee8f5;border-bottom:1px solid #d5e2f2;padding:5px;font-weight:600;}
QTableView,QTableWidget,QTreeView,QListWidget {border:1px solid #d7e3f2;border-radius:8px;gridline-color:#e6edf7;alternate-background-color:#f6faff;selection-background-color:#dbeaff;selection-color:#143b7d;}
QTabBar::tab {border-radius:6px;color:#526a8a;}
QTabBar::tab:selected {background:#e7f0ff;color:#174fc0;border-bottom:2px solid #316cf1;}
QLineEdit:focus,QTextEdit:focus,QPlainTextEdit:focus,QComboBox:focus,QSpinBox:focus {border:1px solid #457cfa;background:#fafdff;}
QProgressBar::chunk {background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #285cd8,stop:1 #549dfd);}
QPushButton#secondary:hover:enabled {background:#ecf4ff;color:#104db8;border-color:#8eb2ef;}
QPushButton#secondary:disabled {background:#eef2f7;color:#6c7e99;border-color:#d3dfee;}
"""

STATION_STYLE = """
QMainWindow, QDialog {background:#f2f5f9;}
QWidget {color:#192943;font-family:"Ubuntu Sans","Noto Sans CJK SC";font-size:14px;}
QFrame#sidebar {background:#142139;border:0;border-radius:0;}
QLabel#navBrand {color:white;padding:0px 0px 0px 6px;border-left:1px solid #53617a}
QLabel#navGroup {background:transparent;color:#a2b1c8;font-size:12px;padding:6px 8px 3px;font-weight:400;}
QFrame#sidebar QPushButton#nav {color:#d3dcec;border:1px solid transparent;text-align:left;background:transparent;border-radius:7px;padding:6px 11px;font-size:14px;font-weight:400;}
QFrame#sidebar QPushButton#nav:checked {color:white;background:#345ee6;border:1px solid #486cf0;font-weight:600;}
QFrame#sidebar QPushButton#nav:hover:!checked {background:#233957;}
QFrame#sidebar QPushButton#nav:focus {border-color:#94b3f9;}
QFrame#sidebar QScrollBar:vertical {width:5px;background:#19283f;}
QFrame#sidebar QScrollBar::handle:vertical {background:#405579;border-radius:2px;}
QFrame#platformHeader {background:white;border-radius:0;border:0;border-bottom:1px solid #e0e6ee;}
QFrame#deviceContext {border:0;background:transparent;}
QLabel#pageTitle {font-size:23px;color:#132039;}
QLabel#readingTitle {font-size:14px;color:#40516c;}
QFrame#healthCard, QFrame#workflowCard, QFrame#panel {border-radius:11px;border:1px solid #e1e7ef;background:white;}
QFrame#healthCard QLabel#sectionTitle {font-size:16px;color:#14233c;padding:2px 0;}
QFrame#healthCard QLabel#healthValue {font-size:26px;color:#14223a;padding:0;background:transparent;}
QLabel#cardCaption,QLabel#subtitle,QLabel#fieldLabel,QLabel#cardHint,QLabel#captureScope {color:#596c86;font-size:13px;}
QLabel#recordChip{background:#e9effb;color:#405477;border:0;border-radius:6px;}
QPushButton {background:#315ee6;border:1px solid #315add;color:white;padding:7px 13px;border-radius:7px;font-size:14px;font-weight:500;}
QPushButton#secondary,QPushButton#domainNav {color:#2d4262;background:#ffffff;border:1px solid #d5deea;}
QFrame#platformHeader QPushButton:checked {color:#2d58e0;background:#edf2ff;border:1px solid #edf2ff;font-weight:600;}
QFrame#platformHeader QPushButton#secondary:!checked,QFrame#platformHeader QPushButton#domainNav:!checked {border:1px solid transparent;}
QFrame#platformHeader QPushButton:!checked:hover:enabled {background:#f1f5fc;color:#2146ba;}
QPushButton#textLink{background:transparent;color:#305de2;padding:4px 5px;border:none;font-size:13px;}
QPushButton#jointTile {background:#e9f0ff;color:#213e6b;border:1px solid #e9f0ff;padding:3px 0;font-weight:600;font-size:14px;}
QPushButton#jointTile[state="missing"] {background:#f5f7fa;border-color:#eef1f5;color:#73819a;}
QPushButton#jointTile[state="fault"] {background:#fff1ef;border-color:#eda39a;color:#b53431;}
QPushButton#jointTile:hover,QPushButton#jointTile:focus {border-color:#2856ec;}
QPushButton:disabled,QPushButton#secondary:disabled,QPushButton#domainNav:disabled {color:#8796ae;border:1px solid #e0e7ef;background:#f2f5f9;}
QTabWidget::pane {background:white;border-radius:10px;border:1px solid #dfe6ef;}
QTabBar::tab {background:transparent;border:none;border-bottom:3px solid transparent;color:#526581;padding:8px 13px;font-size:14px;}
QTabBar::tab:selected {background:transparent;border-bottom:3px solid #315ee6;color:#2655dd;font-weight:600;}
QTabBar::tab:hover {background:#eaf0fa;}
QHeaderView::section {background:#f3f6fa;color:#53637c;border:0;border-bottom:1px solid #e1e7ef;padding:6px;font-size:13px;font-weight:500;}
QTableWidget,QTableView,QTreeWidget,QListWidget {background:white;alternate-background-color:#f8fafd;gridline-color:#e8edf4;border:1px solid #e1e7ef;border-radius:7px;font-size:13px;selection-background-color:#e5edff;selection-color:#2349b2;}
QLineEdit,QComboBox,QPlainTextEdit,QTextEdit,QDateTimeEdit,QSpinBox,QDoubleSpinBox {border:1px solid #cfdae9;color:#162b48;background:#fff;border-radius:6px;padding:6px 8px;}
QLineEdit:focus,QComboBox:focus,QPlainTextEdit:focus,QTextEdit:focus,QDateTimeEdit:focus,QSpinBox:focus {border:1px solid #3c68fc;}
QComboBox:disabled,QLineEdit:disabled,QSpinBox:disabled {background:#f5f7fb;color:#64748c;}
QScrollBar:vertical {width:8px;background:transparent;}
QScrollBar::handle:vertical {background:#bfcbdc;border-radius:4px;min-height:26px;}
QLabel#trendEmpty {font-size:14px;background:#f8fafd;border:1px dashed #dce5f1;color:#647893;}
QGroupBox {background:white;border:1px solid #e0e7ef;border-radius:10px;margin-top:14px;padding:12px 8px 5px;font-weight:600;}
QGroupBox::title {subcontrol-origin:margin;left:11px;padding:0 6px;}
"""

