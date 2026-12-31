pragma solidity 0.4.25;

contract AddressBalance {
    uint reserved;

    function surplus() public view returns (uint) {
        return this.balance - reserved;
    }
}
