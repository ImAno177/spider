// SPDX-License-Identifier: MIT
pragma solidity 0.8.20;

type Amount is uint256;

using {add as +} for Amount global;

error Unauthorized(address caller);

function add(Amount a, Amount b) pure returns (Amount) {
    return Amount.wrap(Amount.unwrap(a) + Amount.unwrap(b));
}

function freeHelper(uint256 x) pure returns (uint256) {
    return x * 2;
}

interface IKinds {
    function external_() external returns (uint256);
}

library MathLib {
    function twice(uint256 x) internal pure returns (uint256) {
        return x * 2;
    }

    function linked(uint256 x) public pure returns (uint256) {
        return x + 1;
    }
}

abstract contract Base {
    uint256 internal constant LIMIT = 10;
    uint256 internal counter = 1;

    event Hit(uint256 value);

    modifier guarded() virtual {
        require(counter < LIMIT, "limit");
        _;
    }

    function hook() internal virtual returns (uint256);

    function overridable() public virtual returns (uint256) {
        return counter;
    }
}

contract FunctionKinds is Base, IKinds {
    using MathLib for uint256;

    address public immutable owner;
    uint256 public total;

    constructor() {
        owner = msg.sender;
    }

    modifier guarded() override {
        if (msg.sender != owner) revert Unauthorized(msg.sender);
        _;
    }

    receive() external payable {
        total += msg.value;
    }

    fallback() external payable {
        total += 1;
    }

    function external_() external override guarded returns (uint256) {
        return hook();
    }

    function hook() internal override returns (uint256) {
        emit Hit(counter);
        return counter.twice() + freeHelper(counter);
    }

    function overridable() public override returns (uint256) {
        return super.overridable() + MathLib.linked(1);
    }

    function overloaded(uint256 x) public pure returns (uint256) {
        unchecked {
            return x + 1;
        }
    }

    function overloaded(uint256 x, uint256 y) public pure returns (uint256) {
        return Amount.unwrap(Amount.wrap(x) + Amount.wrap(y));
    }

    function viewer() external view returns (uint256 result) {
        assembly {
            result := sload(total.slot)
        }
    }

    function guardedCall(IKinds target) private returns (bool) {
        try target.external_() returns (uint256 value) {
            return value > 0;
        } catch {
            return false;
        }
    }
}
