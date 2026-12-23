# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2022 FreeCAD Project Association
# SPDX-FileNotice: Part of the AddonManager.

################################################################################
#                                                                              #
#   This addon is free software: you can redistribute it and/or modify         #
#   it under the terms of the GNU Lesser General Public License as             #
#   published by the Free Software Foundation, either version 2.1              #
#   of the License, or (at your option) any later version.                     #
#                                                                              #
#   This addon is distributed in the hope that it will be useful,              #
#   but WITHOUT ANY WARRANTY; without even the implied warranty                #
#   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.                    #
#   See the GNU Lesser General Public License for more details.                #
#                                                                              #
#   You should have received a copy of the GNU Lesser General Public           #
#   License along with this addon. If not, see https://www.gnu.org/licenses    #
#                                                                              #
################################################################################

"""Provides a class for showing the list view and detail view at the same time."""

from Addon import Addon
from Widgets.addonmanager_widget_package_details_view import PackageDetailsView
from Widgets.addonmanager_widget_view_selector import AddonManagerDisplayStyle
from addonmanager_package_details_controller import PackageDetailsController
from package_list import PackageList


from PySideWrapper import QtCore, QtWidgets


class CompositeView(QtWidgets.QWidget):
    """A widget that displays the Addon Manager's top bar, the list of Addons beside the details
    of the selected one, and the progress bar. The list takes a quarter of the width and only
    shows names: everything else is part of the details."""

    LIST_SHARE = 1
    DETAILS_SHARE = 3

    install = QtCore.Signal(Addon)
    uninstall = QtCore.Signal(Addon)
    update = QtCore.Signal(Addon)
    execute = QtCore.Signal(Addon)
    update_status = QtCore.Signal(Addon)
    check_for_update = QtCore.Signal(Addon)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.package_details = PackageDetailsView(self)
        self.package_details_controller = PackageDetailsController(self.package_details)
        self.package_list = PackageList(self)
        self.package_list.set_view_style(AddonManagerDisplayStyle.COMPOSITE)
        self.package_details.button_bar.set_show_back_button(False)
        self._setup_ui()
        self._setup_connections()

    def setModel(self, model):
        self.package_list.setModel(model)

    def _setup_ui(self):
        # The bar and the progress belong to both panes, so they get the whole width.
        self.main_layout = QtWidgets.QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.addWidget(self.package_list.ui.view_bar)
        self.pane_layout = QtWidgets.QHBoxLayout()
        self.pane_layout.setSpacing(12)
        for pane, share in (
            (self.package_list, self.LIST_SHARE),
            (self.package_details, self.DETAILS_SHARE),
        ):
            pane.layout().setContentsMargins(0, 0, 0, 0)
            # What a pane shows must not change its width.
            pane.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Expanding)
            self.pane_layout.addWidget(pane, share)
        self.main_layout.addLayout(self.pane_layout, 1)
        self.main_layout.addWidget(self.package_list.ui.progress_bar)

    def _setup_connections(self):
        self.package_list.itemSelected.connect(self.addon_selected)
        self.package_details_controller.install.connect(self.install)
        self.package_details_controller.uninstall.connect(self.uninstall)
        self.package_details_controller.update.connect(self.update)
        self.package_details_controller.execute.connect(self.execute)
        self.package_details_controller.update_status.connect(self.update_status)

    def addon_selected(self, addon):
        """Show the details of an addon."""
        self.package_details_controller.show_addon(addon)
